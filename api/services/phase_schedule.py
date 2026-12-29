"""Confirmed, on-demand light schedule changes on the configured Shelly relay."""
from copy import deepcopy
import hashlib
import json
import re
from threading import RLock

import httpx
from fastapi import HTTPException

from services.shelly_history import device_target
from services.tent_urls import validate_source_url
from services.grow_write_service import validate_resulting_profile, verification_matches

# Serialize transitions within the API process, including their compensation.
phase_write_lock = RLock()


class ScheduleError(ValueError):
    pass


def minutes(value):
    if not isinstance(value, str) or not re.fullmatch(r"(?:[01][0-9]|2[0-3]):[0-5][0-9]", value):
        raise ScheduleError("Use a valid HH:MM time.")
    h, m = map(int, value.split(":"))
    return h * 60 + m


def daily_time(spec):
    parts = spec.split() if isinstance(spec, str) else []
    if len(parts) == 5:
        parts.insert(0, "0")
    if len(parts) == 7 and parts[-1] == "*":
        parts.pop()
    if len(parts) != 6 or parts[0] != "0" or parts[3:5] != ["*", "*"]:
        return None
    days = parts[5].upper()
    if days not in ("*", "0-6", "1-7", "MON-SUN", "SUN-SAT") and set(days.split(",")) not in (
            set("0,1,2,3,4,5,6".split(",")), set("1,2,3,4,5,6,7".split(",")),
            set("MON,TUE,WED,THU,FRI,SAT,SUN".split(","))):
        return None
    try:
        if not (parts[1].isdigit() and parts[2].isdigit()):
            return None
        value = f"{int(parts[2]):02d}:{int(parts[1]):02d}"
        minutes(value)
        return value
    except (ValueError, ScheduleError):
        return None


def jobs_by_id(snapshot):
    if not isinstance(snapshot, dict) or type(snapshot.get("rev")) is not int or not isinstance(snapshot.get("jobs"), list):
        raise ScheduleError("Shelly did not return a valid schedule revision.")
    jobs = {}
    for job in snapshot["jobs"]:
        if (not isinstance(job, dict) or type(job.get("id")) is not int or job["id"] in jobs
                or type(job.get("enable")) is not bool or not isinstance(job.get("timespec"), str)
                or not isinstance(job.get("calls"), list) or not all(isinstance(c, dict) for c in job["calls"])):
            raise ScheduleError("Shelly returned an unsupported schedule.")
        jobs[job["id"]] = job
    return jobs


def relevant_calls(job):
    return [call for call in job["calls"]
            if str(call.get("method", "")).lower().startswith(("switch.", "light."))
            and (not isinstance(call.get("params"), dict) or call["params"].get("id", 0) == 0)]


def light_jobs(snapshot):
    """Reuse an unambiguous disabled daily pair after drying."""
    enabled, disabled = {}, {}
    for job in jobs_by_id(snapshot).values():
        calls = job["calls"]
        relevant = relevant_calls(job)
        if not relevant:
            continue
        call = relevant[0]
        params = call.get("params")
        simple = (len(calls) == 1 and str(call.get("method", "")).lower() == "switch.set" and isinstance(params, dict)
                  and set(params) == {"id", "on"} and type(params["id"]) is int
                  and type(params["on"]) is bool and daily_time(job["timespec"]) is not None)
        if not simple:
            if job["enable"]:
                raise ScheduleError("Conflicting or non-daily light schedules. Edit these on the Shelly first.")
            continue
        if job["enable"]:
            if params["on"] in enabled:
                raise ScheduleError("Multiple enabled light schedules. Edit these on the Shelly first.")
            enabled[params["on"]] = job
        else:
            disabled.setdefault(params["on"], []).append(job)
    for on, choices in disabled.items():
        if on not in enabled and len(choices) == 1:
            enabled[on] = choices[0]
        elif on not in enabled and len(choices) > 1:
            raise ScheduleError("Multiple disabled light schedules. Edit these on the Shelly first.")
    if len(snapshot["jobs"]) + 2 - len(enabled) > 20:
        raise ScheduleError("Not enough free Shelly schedule slots.")
    return enabled


def drying_jobs(snapshot):
    """Disable all enabled schedules dedicated to this output, never mixed jobs."""
    jobs = []
    for job in jobs_by_id(snapshot).values():
        if not job["enable"] or not relevant_calls(job):
            continue
        if len(job["calls"]) != len(relevant_calls(job)):
            raise ScheduleError("A mixed light schedule cannot be disabled safely. Edit it on the Shelly first.")
        jobs.append(job)
    return jobs


def fingerprint(base, snapshot):
    jobs = jobs_by_id(snapshot)
    return hashlib.sha256(json.dumps([base, snapshot["rev"], sorted(jobs.items())],
                                     sort_keys=True, separators=(",", ":")).encode()).hexdigest()


def desired_job(on, value):
    m = minutes(value)
    return {"enable": True, "timespec": f"0 {m % 60} {m // 60} * * *",
            "calls": [{"method": "Switch.Set", "params": {"id": 0, "on": on}}]}


def job_fields(job):
    return {key: job[key] for key in ("enable", "timespec", "calls")}


def equivalent(first, second):
    def calls(job):
        return [{**c, "method": str(c.get("method", "")).lower()} for c in job["calls"]]
    return (first["enable"] == second["enable"] and calls(first) == calls(second)
            and (first["timespec"] == second["timespec"] or
                 daily_time(first["timespec"]) is not None and daily_time(first["timespec"]) == daily_time(second["timespec"])))


class ShellySchedule:
    def __init__(self, base, user, password):
        self.base = validate_source_url(base, resolve=True)
        self.client = httpx.Client(timeout=5.0, follow_redirects=False, trust_env=False)
        self.auths = [httpx.DigestAuth(user, password), (user, password), None] if user else [None]
        self.auth = None
        self.authenticated = False

    def close(self):
        self.client.close()

    def rpc(self, method, params=None):
        # Do not retry an uncertain mutation. Only a definite HTTP 401 allows
        # authentication negotiation; never follow redirects.
        for auth in ([self.auth] if self.authenticated else self.auths):
            try:
                response = self.client.post(f"{self.base}/rpc/{method}", json=params or {}, auth=auth)
                if response.status_code == 401 and not self.authenticated:
                    continue
                response.raise_for_status()
                result = response.json()
                if not isinstance(result, dict) or "error" in result or "code" in result:
                    raise ScheduleError(f"Shelly rejected {method}.")
                self.auth, self.authenticated = auth, True
                return result
            except (httpx.HTTPError, ValueError) as exc:
                raise ScheduleError(f"Shelly {method} failed; verify device availability.") from exc
        raise ScheduleError("Shelly authentication failed.")

    def snapshot(self):
        return self.rpc("Schedule.List")

    def verify_relay(self, *, off=False):
        status = self.rpc("Switch.GetStatus", {"id": 0})
        if type(status.get("output")) is not bool:
            raise ScheduleError("The configured light Shelly is not a switchable relay.")
        if off and status["output"]:
            raise ScheduleError("The Shelly did not confirm the light is OFF.")
        return status["output"]

    def turn_off(self):
        if self.verify_relay():
            self.rpc("Switch.Set", {"id": 0, "on": False})
        self.verify_relay(off=True)


def open_device(legacy, tent_id):
    tent = legacy.get_tent_by_id(tent_id)
    if not tent:
        raise HTTPException(404, "Tent not found.")
    try:
        # Validate a current controller configuration, not a possibly historical
        # IP belonging to a different tent. This read is only on demand.
        with httpx.Client(timeout=5.0, follow_redirects=False, trust_env=False) as client:
            response = client.get(validate_source_url(tent["source_url"], resolve=True))
            response.raise_for_status()
            payload = response.json()
        if not isinstance(payload, dict):
            raise ScheduleError("Invalid controller configuration.")
        base, gen = device_target(payload, "light")
        if gen < 2 or payload.get("cur.shelly.light.meteringOnly") is True:
            raise ScheduleError("A switchable Shelly Gen2 or later is required.")
        # Do not accidentally schedule the main switch or another configured role.
        for role in ("main", "humidifier", "heater", "heatmat", "fan", "exhaust"):
            try:
                other, _ = device_target(payload, role)
            except (ValueError, TypeError):
                continue
            if other == base:
                raise ScheduleError("The light Shelly is shared with another device role.")
        return ShellySchedule(base, str(tent.get("shelly_main_user") or "").strip(),
                              legacy._stored_shelly_main_password(tent))
    except (ValueError, TypeError, httpx.HTTPError) as exc:
        raise ScheduleError("No compatible, independently configured light Shelly is available.") from exc


def profile_fields(state):
    runtime = state.get("runtime") or state.get("stored") or {}
    raw_phase = runtime.get("currentPhase")
    try:
        phase = int(raw_phase)
    except (TypeError, ValueError):
        raise ScheduleError("Controller did not confirm the grow phase.") from None
    if phase not in (1, 2, 3):
        raise ScheduleError("Controller did not confirm the grow phase.")
    return {"currentPhase": phase,
            "floweringStart": runtime.get("floweringStart") or None,
            "dryingStart": runtime.get("dryingStart") or None}


def preview(legacy, tent_id, service, phase):
    device = open_device(legacy, tent_id)
    try:
        output = device.verify_relay()
        snapshot = device.snapshot()
        jobs = light_jobs(snapshot) if phase != 3 else {}
        if phase == 3:
            drying_jobs(snapshot)
        state = service.get_grow_profile(tent_id)
        if not state["writeEnabled"] or not verification_matches(state["state"], profile_fields(state["state"])):
            raise ScheduleError("Backend writes are disabled or stored and runtime profiles differ.")
        return {"revision": fingerprint(device.base, snapshot), "profile": profile_fields(state["state"]),
                "on_time": daily_time(jobs[True]["timespec"]) if True in jobs else None,
                "off_time": daily_time(jobs[False]["timespec"]) if False in jobs else None,
                "enabled": any(j["enable"] for j in jobs.values()) if phase != 3 else bool(drying_jobs(snapshot)),
                "output": output}
    finally:
        device.close()


class ScheduleTransaction:
    def __init__(self, device, snapshot):
        self.device = device
        self.original = deepcopy(jobs_by_id(snapshot))
        self.expected = deepcopy(self.original)
        self.rev = snapshot["rev"]
        self.pending = None

    def check(self):
        current = self.device.snapshot()
        if current["rev"] != self.rev or jobs_by_id(current) != self.expected:
            raise ScheduleError("Shelly schedules changed during the operation.")
        return current

    def change(self, old, wanted):
        if old and equivalent(old, wanted):
            return
        self.check()
        self.pending = (old, wanted)
        if old:
            result = self.device.rpc("Schedule.Update", {"id": old["id"], "enable": wanted["enable"], "timespec": wanted["timespec"]})
            job_id = old["id"]
        else:
            result = self.device.rpc("Schedule.Create", wanted)
            job_id = result.get("id")
            if type(job_id) is not int or job_id in self.expected:
                raise ScheduleError("Shelly did not confirm the new schedule ID.")
        current = self.device.snapshot()
        actual = jobs_by_id(current)
        if (job_id not in actual or not equivalent(actual[job_id], wanted)
                or {k: v for k, v in actual.items() if k != job_id} != {k: v for k, v in self.expected.items() if k != job_id}
                or current["rev"] != result.get("rev") or current["rev"] == self.rev):
            raise ScheduleError("Shelly schedule write could not be verified.")
        self.expected, self.rev, self.pending = deepcopy(actual), current["rev"], None

    def apply(self, jobs, on_time, off_time):
        for on, value in ((True, on_time), (False, off_time)):
            self.change(jobs.get(on), desired_job(on, value))
        pair = light_jobs(self.check())
        if set(pair) != {True, False} or not all(j["enable"] for j in pair.values()) or daily_time(pair[True]["timespec"]) != on_time or daily_time(pair[False]["timespec"]) != off_time:
            raise ScheduleError("Shelly did not confirm both enabled schedules.")

    def dry(self, jobs):
        for job in jobs:
            self.change(job, {**job_fields(job), "enable": False})
        if drying_jobs(self.check()):
            raise ScheduleError("Shelly still has enabled light schedules.")
        self.device.turn_off()

    def rollback(self):
        """Undo only our known changes, never overwrite unrelated concurrent edits."""
        try:
            current = self.device.snapshot()
            actual = jobs_by_id(current)
            if self.pending is not None:
                # A response may have been lost. Only restore if the entire snapshot
                # matches either our previous state or exactly the pending operation.
                old, wanted = self.pending
                affected = old["id"] if old else None
                if actual != self.expected:
                    if affected is None:
                        added = set(actual) - set(self.expected)
                        if len(added) != 1:
                            return False
                        affected = added.pop()
                    if (affected not in actual or not equivalent(actual[affected], wanted)
                            or {k: v for k, v in actual.items() if k != affected} != {k: v for k, v in self.expected.items() if k != affected}):
                        return False
            elif actual != self.expected or current["rev"] != self.rev:
                return False
            expected = deepcopy(actual)
            rev = current["rev"]
            for job_id in sorted(set(actual) | set(self.original)):
                if actual.get(job_id) == self.original.get(job_id):
                    continue
                latest = self.device.snapshot()
                if jobs_by_id(latest) != expected or latest["rev"] != rev:
                    return False
                if job_id not in self.original:
                    result = self.device.rpc("Schedule.Delete", {"id": job_id})
                    expected.pop(job_id)
                elif job_id in actual:
                    result = self.device.rpc("Schedule.Update", {"id": job_id, **job_fields(self.original[job_id])})
                    expected[job_id] = self.original[job_id]
                else:
                    return False
                rev = result.get("rev")
            restored = jobs_by_id(self.device.snapshot())
            return set(restored) == set(self.original) and all(equivalent(restored[k], self.original[k]) for k in restored)
        except (ScheduleError, KeyError, TypeError):
            return False


def transition(legacy, tent_id, service, request, username):
    with phase_write_lock:
        device = open_device(legacy, tent_id)
        transaction = None
        profile_attempted = False
        try:
            device.verify_relay()
            snapshot = device.snapshot()
            if fingerprint(device.base, snapshot) != request.revision:
                raise ScheduleError("Shelly schedule changed. Reopen the dialog and confirm again.")
            phase = request.patch.currentPhase
            jobs = drying_jobs(snapshot) if phase == 3 else light_jobs(snapshot)
            before = service.get_grow_profile(tent_id)
            if (not before["writeEnabled"] or profile_fields(before["state"]) != request.expected_profile.model_dump()
                    or not verification_matches(before["state"], profile_fields(before["state"]))):
                raise ScheduleError("Grow profile changed or writes are disabled. Reopen the dialog.")
            patch = request.patch.model_dump(exclude_unset=True)
            validate_resulting_profile(patch, before["state"])
            transaction = ScheduleTransaction(device, snapshot)
            if phase == 3:
                transaction.dry(jobs)
            else:
                transaction.apply(jobs, request.on_time, request.off_time)
            current = service.get_grow_profile(tent_id)
            if (not current["writeEnabled"] or not verification_matches(current["state"], profile_fields(before["state"]))):
                raise ScheduleError("Grow profile changed while updating the light schedule.")
            profile_attempted = True
            result = service.update_grow_profile(tent_id, request.patch, username)
            if result.get("verified") is not True:
                raise ScheduleError("Grow profile write was not verified.")
            transaction.check()
            if phase == 3:
                device.verify_relay(off=True)
            return {**result, "schedule": {"verified": True, "enabled": phase != 3,
                                           "output_off": True if phase == 3 else None,
                                           "on_time": request.on_time, "off_time": request.off_time}}
        except (ScheduleError, HTTPException, ValueError) as exc:
            if transaction is None:
                raise
            if not profile_attempted:
                restored = transaction.rollback()
            else:
                # Never roll back the light schedule if the controller may have
                # committed the new phase. Only compensate a confirmed old profile.
                try:
                    current = service.get_grow_profile(tent_id)["state"]
                    restored = verification_matches(current, profile_fields(before["state"])) and transaction.rollback()
                except Exception:
                    restored = False
            message = ("Original light schedule restored. Grow profile change was not confirmed. Check the current light output."
                       if restored else "Transition was not fully verified. Check the Shelly schedule and grow profile before retrying.")
            raise HTTPException(502, detail={"code": "flowering_transition_failed", "message": message}) from exc
        finally:
            device.close()
            # Refresh only on demand; invalidate the existing derived schedule cache.
            with legacy.SHELLY_SCHEDULE_CACHE_LOCK:
                for key in list(legacy.SHELLY_SCHEDULE_CACHE):
                    if key[:2] == (tent_id, "light"):
                        legacy.SHELLY_SCHEDULE_CACHE.pop(key, None)
