"""
Fast, sandbox-free: a test case that ends in the overshoot runs again (ticket 23).
Noise can't be scripted on a real jail, so the judged times here are scripted.
    .venv/bin/python -m unittest tests.test_overshoot -v
"""
import asyncio
import os
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from calibrate import Calibrator
from config import WorkerConfig
from judge import Judge
from languages import get_language
from models import TestStatus
from sandbox import SandboxResult

PASSED, TLE = TestStatus.PASSED, TestStatus.TIMEOUT


class ScriptedSandbox:
    """Each run takes the next scripted judged time, and is classified on it as sandbox.py does."""

    def __init__(self, times_ms, hit_wall=False):
        self.times_ms = times_ms
        self.hit_wall = hit_wall   # every run stopped by the wall limit instead
        self.overshoots = []       # the overshoot each run was given

    async def run(self, *, time_limit_ms, overshoot_ms=0, **_):
        self.overshoots.append(overshoot_ms)
        run = len(self.overshoots)
        t = self.times_ms[run - 1]
        return SandboxResult(stdout=f"run {run}\n", stderr="", nsjail_log="", exit_code=0,
                             time_limit_hit="wall" if self.hit_wall else "cpu" if t > time_limit_ms else None,
                             oom_killed=False,
                             runtime_ms=t, signal=None, peak_memory_mb=run, time_ms=t, answer=f"{run}\n")


def scripted_judge(times_ms, **kw):
    judge = Judge(WorkerConfig())
    judge.sandbox = ScriptedSandbox(times_ms, **kw)
    return judge


def judge_test_case(judge, limit_ms=1000, stop_on_failure=True):
    [outcome] = asyncio.run(judge._run_test_cases(
        job_id="j", command=[], code_dir="", toolchain=None, test_cases=[{"input": ""}],
        time_limit_ms=limit_ms, memory_limit=64, lang=get_language("python"),
        stop_on_failure=stop_on_failure, checker=None))
    return outcome


class TestOvershoot(unittest.TestCase):
    def test_a_test_case_in_the_overshoot_runs_again_until_one_run_decides(self):
        # The overshoot is 10% of the enforced limit, at least 50 ms: 100 ms at 1000, 50 at 300.
        for limit, times, status in (
                (1000, [990], PASSED),               # under the limit: kept
                (1000, [1101], TLE),                 # past the overshoot: at once
                (1000, [1050, 990], PASSED),         # the first run under the limit decides
                (1000, [1100, 1200], TLE),           # a re-run past the overshoot decides too
                (1000, [1050, 1050, 990], PASSED),
                (1000, [1050, 1050, 1050], TLE),     # at most two re-runs
                (300, [350, 290], PASSED)):          # the 50 ms floor
            for task, stop_on_failure in (("SUBMIT_CODE", True), ("RUN_CODE", False)):
                with self.subTest(limit=limit, times=times, task=task):
                    judge = scripted_judge(times)
                    outcome = judge_test_case(judge, limit, stop_on_failure)
                    self.assertEqual(judge.sandbox.overshoots, [max(limit // 10, 50)] * len(times))
                    self.assertEqual(outcome.status, status)
                    if status == TLE:
                        self.assertEqual(outcome.reason, "cpu time limit exceeded")
                    # The outcome is the last run's alone: answer, debug output, memory and times.
                    run = len(times)
                    self.assertEqual((outcome.std_output, outcome.memory_mb, outcome.time_ms, outcome.runtime_ms),
                                     (f"run {run}\n", run, times[-1], times[-1]))
                    self.assertEqual(outcome.actual_output, f"{run}\n" if status == PASSED else "")

    def test_only_the_judged_time_sends_a_run_back(self):
        # A run that something else stopped decides alone, even with its judged time in the
        # overshoot: here the wall limit, as for a program that makes system calls nonstop (32).
        judge = scripted_judge([1050], hit_wall=True)
        outcome = judge_test_case(judge)
        self.assertEqual((len(judge.sandbox.overshoots), outcome.reason), (1, "wall time limit exceeded"))

    def test_each_re_run_is_logged_with_its_job_id(self):
        # Seam A counts these lines (test_executor.reruns), since a real jail can't be
        # made to land in the overshoot.
        with self.assertLogs("judge", "INFO") as logs:
            judge_test_case(scripted_judge([1050, 1050, 990]))
        self.assertEqual(sum("[j] " in line and "running it again" in line for line in logs.output), 2)

    def test_calibration_has_no_overshoot_and_runs_each_sample_once(self):
        judge = scripted_judge([1001])
        entries, failure, _ = asyncio.run(Calibrator(judge)._measure_solution(
            "j", "reference", get_language("python"), [], "", [{"input": ""}], 1, 1000, 64, None))
        self.assertEqual(judge.sandbox.overshoots, [0])
        self.assertEqual(failure.status, TLE)
        self.assertEqual(len(entries[0]["samples"]), 1)


if __name__ == "__main__":
    unittest.main()
