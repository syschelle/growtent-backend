import copy
import unittest
from types import SimpleNamespace
from unittest.mock import patch
from threading import RLock

from fastapi import HTTPException
from pydantic import ValidationError

from models.schemas import PhaseTransitionRequest
from services.phase_schedule import (
    ScheduleError, ScheduleTransaction, daily_time, desired_job, drying_jobs,
    fingerprint, light_jobs, transition,
)


def entry(idx, on, time, enabled=True):
    return {"id": idx, **desired_job(on, time), "enable": enabled}


class FakeShelly:
    base = "http://192.168.1.40"

    def __init__(self, jobs):
        self.jobs = copy.deepcopy(jobs)
        self.rev = 7
        self.output = True
        self.commands = []
        self.fail_method = None

    def snapshot(self):
        return {"rev": self.rev, "jobs": copy.deepcopy(self.jobs)}

    def rpc(self, method, params):
        self.commands.append((method, copy.deepcopy(params)))
        if method == "Schedule.Create":
            job = {"id": max([j["id"] for j in self.jobs] + [0]) + 1, **params}
            self.jobs.append(job)
        elif method == "Schedule.Update":
            job = next(j for j in self.jobs if j["id"] == params["id"])
            job.update(params)
        elif method == "Schedule.Delete":
            self.jobs = [j for j in self.jobs if j["id"] != params["id"]]
            job = {}
        else:
            raise AssertionError(method)
        self.rev += 1
        if self.fail_method == method:
            self.fail_method = None
            raise ScheduleError("Lost write response")
        return {"rev": self.rev, "id": job.get("id")}

    def verify_relay(self, off=False):
        if off and self.output:
            raise ScheduleError("Light still on")
        return self.output

    def turn_off(self):
        self.output = False
        self.commands.append(("Switch.Set", {"id": 0, "on": False}))
        self.verify_relay(off=True)

    def close(self):
        pass


class FakeService:
    def __init__(self, phase=1):
        self.profile = {"currentPhase": phase, "floweringStart": "2026-12-01" if phase != 1 else None,
                        "dryingStart": "2026-12-20" if phase == 3 else None}
        self.fail = False

    def get_grow_profile(self, _):
        return {"writeEnabled": True, "state": {"stored": self.profile.copy(), "runtime": self.profile.copy()}}

    def update_grow_profile(self, _, payload, username):
        if self.fail:
            raise HTTPException(502, "Controller unavailable")
        self.profile.update(payload.model_dump(exclude_unset=True))
        return {"verified": True, "state": self.get_grow_profile(1)["state"]}


def request(device, service, phase, on=None, off=None, **dates):
    return PhaseTransitionRequest(revision=fingerprint(device.base, device.snapshot()),
                                  expected_profile=service.profile, on_time=on, off_time=off,
                                  patch={"currentPhase": phase, **dates}, confirmed=True)


class PhaseTransitionTests(unittest.TestCase):
    def setUp(self):
        self.legacy = SimpleNamespace(SHELLY_SCHEDULE_CACHE_LOCK=RLock(), SHELLY_SCHEDULE_CACHE={})
        self.other = {"id": 9, "enable": True, "timespec": "0 0 0 * * *",
                      "calls": [{"method": "Switch.Set", "params": {"id": 1, "on": True}}]}

    def run_transition(self, device, service, req):
        with patch("services.phase_schedule.open_device", return_value=device):
            return transition(self.legacy, 3, service, req, "admin")

    def test_flowering_and_vegetative_reuse_existing_jobs(self):
        device = FakeShelly([entry(1, True, "08:00"), entry(2, False, "02:00"), self.other])
        service = FakeService()
        result = self.run_transition(device, service, request(device, service, 2, "19:30", "07:30", floweringStart="2026-12-05"))
        self.assertTrue(result["verified"] and result["schedule"]["verified"])
        self.assertEqual(service.profile["currentPhase"], 2)
        self.assertEqual(daily_time(device.jobs[0]["timespec"]), "19:30")
        self.assertEqual(daily_time(device.jobs[1]["timespec"]), "07:30")
        self.assertEqual(device.jobs[2], self.other)
        self.assertTrue(device.output)
        result = self.run_transition(device, service, request(device, service, 3, dryingStart="2026-12-20"))
        self.assertFalse(result["schedule"]["enabled"])
        self.assertTrue(result["schedule"]["output_off"])
        self.assertFalse(device.output)
        self.assertEqual(drying_jobs(device.snapshot()), [])
        self.assertEqual(device.jobs[2], self.other)
        self.run_transition(device, service, request(device, service, 1, "06:00", "00:00", floweringStart=None, dryingStart=None))
        self.assertEqual(len(device.jobs), 3)
        self.assertEqual([j["enable"] for j in device.jobs], [True, True, True])
        self.assertEqual(daily_time(device.jobs[0]["timespec"]), "06:00")
        self.assertEqual(daily_time(device.jobs[1]["timespec"]), "00:00")
        self.assertEqual(service.profile["currentPhase"], 1)
        self.assertFalse(device.output)  # no unconfirmed immediate ON

    def test_create_pair_and_preserve_unrelated_jobs(self):
        device = FakeShelly([self.other])
        service = FakeService()
        self.run_transition(device, service, request(device, service, 2, "08:00", "20:00", floweringStart="2026-12-05"))
        self.assertEqual(device.jobs[0], self.other)
        self.assertEqual(len(light_jobs(device.snapshot())), 2)

    def test_conflicting_schedule_and_stale_preview_never_write(self):
        device = FakeShelly([entry(1, True, "08:00"), entry(2, True, "09:00")])
        service = FakeService()
        req = request(device, service, 2, "08:00", "20:00", floweringStart="2026-12-05")
        with self.assertRaises(ScheduleError):
            self.run_transition(device, service, req)
        device.jobs.pop()
        device.rev += 1
        with self.assertRaises(ScheduleError):
            self.run_transition(device, service, req)
        self.assertEqual(device.commands, [])

    def test_failed_controller_write_restores_schedule(self):
        device = FakeShelly([entry(1, True, "06:00"), entry(2, False, "00:00")])
        old = copy.deepcopy(device.jobs)
        service = FakeService()
        service.fail = True
        with self.assertRaises(HTTPException) as exc:
            self.run_transition(device, service, request(device, service, 2, "08:00", "20:00", floweringStart="2026-12-05"))
        self.assertIn("restored", exc.exception.detail["message"])
        self.assertEqual(device.jobs, old)

    def test_lost_create_response_compensates_without_duplicate(self):
        device = FakeShelly([self.other])
        device.fail_method = "Schedule.Create"
        service = FakeService()
        with self.assertRaises(HTTPException):
            self.run_transition(device, service, request(device, service, 2, "08:00", "20:00", floweringStart="2026-12-05"))
        self.assertEqual(device.jobs, [self.other])
        self.assertEqual(service.profile["currentPhase"], 1)

    def test_drying_requires_actual_off_readback(self):
        device = FakeShelly([entry(1, True, "06:00"), entry(2, False, "00:00")])
        original = copy.deepcopy(device.jobs)
        service = FakeService(2)
        device.turn_off = lambda: device.verify_relay(off=True)
        with self.assertRaises(HTTPException):
            self.run_transition(device, service, request(device, service, 3, dryingStart="2026-12-20"))
        self.assertEqual(service.profile["currentPhase"], 2)
        self.assertEqual(device.jobs, original)

    def test_stale_profile_never_writes(self):
        device, service = FakeShelly([]), FakeService()
        req = request(device, service, 2, "08:00", "20:00", floweringStart="2026-12-05")
        service.profile["floweringStart"] = "2026-12-04"
        with self.assertRaises(ScheduleError):
            self.run_transition(device, service, req)
        self.assertEqual(device.commands, [])

    def test_mixed_drying_job_rejected(self):
        mixed = entry(1, True, "08:00")
        mixed["calls"] += self.other["calls"]
        with self.assertRaises(ScheduleError):
            drying_jobs(FakeShelly([mixed]).snapshot())

    def test_schema_rejects_equal_times_unconfirmed_and_dry_with_times(self):
        device, service = FakeShelly([]), FakeService()
        req = request(device, service, 2, "08:00", "20:00", floweringStart="2026-12-05").model_dump(exclude_unset=True)
        for changes in ({"confirmed": False}, {"off_time": "08:00"}, {"on_time": "24:00"},
                        {"patch": {"currentPhase": 3, "dryingStart": "2026-12-20"}}):
            with self.assertRaises(ValidationError):
                PhaseTransitionRequest.model_validate({**req, **changes})


if __name__ == "__main__":
    unittest.main()
