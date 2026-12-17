"""
Fast, sandbox-free checks of the backend wire contract (parse in, payload out).
    python3 -m unittest tests.test_contract -v   (from the worker2 dir)
"""
import asyncio
import base64
import json
import os
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from calibrate import Calibrator
from config import WorkerConfig
from judge import Judge
from languages import get_language
from models import (ExecutionReport, TestCaseResult, TestStatus, parse_job_message, result_payload,
                    safe_base64_decode)
from sandbox import SandboxResult


def b64(s): return base64.b64encode(s.encode()).decode()


class TestInboundParse(unittest.TestCase):
    def _msg(self, **over):
        body = {"jobId": "j1", "language": "Python", "userCode": b64("u"), "driverCode": b64("d"),
                "task": "SUBMIT_CODE", "timeLimit": 2000, "memoryLimit": 128,
                "testCases": [{"input": "1", "expectedOutput": "1"}]}
        body.update(over)
        return json.dumps(body)

    def test_basic_fields(self):
        r = parse_job_message(self._msg())
        self.assertEqual(r.job_id, "j1")
        self.assertEqual(r.language, "python")          # normalized lower
        self.assertEqual(r.user_code, "u")
        self.assertEqual(r.driver_code, "d")
        self.assertEqual(r.time_limit, 2000)
        self.assertEqual(r.memory_limit, 128)
        self.assertEqual(len(r.test_cases), 1)

    def test_snake_case_limits_accepted(self):
        body = json.loads(self._msg())
        del body["timeLimit"]; del body["memoryLimit"]
        body["time_limit"] = 1500; body["memory_limit"] = 64
        r = parse_job_message(json.dumps(body))
        self.assertEqual(r.time_limit, 1500)
        self.assertEqual(r.memory_limit, 64)

    def test_missing_limits_default(self):
        body = json.loads(self._msg())
        del body["timeLimit"]; del body["memoryLimit"]
        r = parse_job_message(json.dumps(body))
        self.assertEqual(r.time_limit, 5000)
        self.assertEqual(r.memory_limit, 50)

    def test_calibrate_adversaries_decoded(self):
        r = parse_job_message(self._msg(task="CALIBRATE", slowCode=b64("slow"), hogCode=b64("hog")))
        self.assertEqual(r.slow_code, "slow")
        self.assertEqual(r.hog_code, "hog")

    def test_checker_is_optional(self):
        self.assertIsNone(parse_job_message(self._msg()).checker)

    def test_checker_is_passed_through(self):
        checker = {"mode": "float", "absEpsilon": 1e-9, "relEpsilon": 1e-4}
        self.assertEqual(parse_job_message(self._msg(checker=checker)).checker, checker)

    def test_malformed_raises(self):
        with self.assertRaises((KeyError, ValueError, TypeError)):
            parse_job_message('{"not":"a job"}')

    def test_base64_padding_tolerated(self):
        self.assertEqual(safe_base64_decode(base64.b64encode(b"abc").decode().rstrip("=")), "abc")


class TestOutboundPayload(unittest.TestCase):
    def test_completed_has_report(self):
        p = json.loads(result_payload("j1", "COMPLETED", '{"x":1}'))
        self.assertEqual(p, {"job_id": "j1", "status": "COMPLETED",
                             "worker_type": "GVISOR_WORKER", "execution_report": '{"x":1}'})

    def test_failed_omits_report(self):
        p = json.loads(result_payload("j1", "FAILED"))
        self.assertEqual(p, {"job_id": "j1", "status": "FAILED", "worker_type": "GVISOR_WORKER"})
        self.assertNotIn("execution_report", p)

    def test_failed_carries_an_optional_error(self):
        p = json.loads(result_payload("j1", "FAILED", error="retries exhausted"))
        self.assertEqual(p, {"job_id": "j1", "status": "FAILED", "worker_type": "GVISOR_WORKER",
                             "error": "retries exhausted"})

    def test_every_test_outcome_carries_time_ms_and_an_optional_reason(self):
        report = ExecutionReport("j1", "python", "RUN_CODE", "TLE", "Time Limit Exceeded", test_results=[
            TestCaseResult(0, TestStatus.PASSED, time_ms=12),
            TestCaseResult(1, TestStatus.TIMEOUT, time_ms=1003, reason="cpu time limit exceeded")])
        outcomes = json.loads(report.to_json())["test_results"]
        self.assertEqual([(t["time_ms"], t["reason"]) for t in outcomes],
                         [(12, None), (1003, "cpu time limit exceeded")])

    def test_a_crash_is_told_once_per_test_outcome_and_in_full_in_runtime_error(self):
        judge = Judge(WorkerConfig())
        trace = "Traceback (most recent call last):\nIndexError: list index out of range"
        for exit_code, signal, stderr, reason, runtime_error in (
                (1, None, trace + "\n", "exit code 1: IndexError", f"Runtime error (exit code 1)\n{trace}"),
                (3, None, "", "exit code 3", "Runtime error (exit code 3)"),
                (139, 11, "", "signal SIGSEGV", "Process killed by SIGSEGV (Segmentation fault)"),
                (159, 31, "", "forbidden syscall", "Process killed by SIGSYS (forbidden syscall)")):
            crash = SandboxResult(stdout="", stderr=stderr, nsjail_log="", exit_code=exit_code, time_limit_hit=None,
                                  oom_killed=False, runtime_ms=5, signal=signal)
            outcome = judge._evaluate_test_case(0, crash, "1", "2", get_language("python"))
            for task in ("RUN_CODE", "SUBMIT_CODE"):
                with self.subTest(reason=reason, task=task):
                    request = parse_job_message(json.dumps({
                        "jobId": "j1", "language": "python", "userCode": "", "driverCode": "", "task": task,
                        "testCases": [{"input": "1", "expectedOutput": "2"}]}))
                    report = json.loads(judge._build_report(request, [outcome]).to_json())
                    published = report["failed_testcase"] or report["test_results"][0]
                    self.assertEqual(set(published), {
                        "index", "status", "input_data", "expected_output", "actual_output", "std_output", "stderr",
                        "runtime_ms", "memory_mb", "reason", "time_ms"})
                    self.assertEqual((published["reason"], published["stderr"]), (reason, stderr.strip()))
                    self.assertEqual(report["runtime_error"], runtime_error)

    def test_calibration_reports_the_drivers_and_the_judged_time_and_no_mix_of_them(self):
        judge = Judge(WorkerConfig())
        # Two test cases, (runtime_ms, driver_ms, time_ms) per run: the driver timed only the first.
        timings = [(r, r, r + 90) for r in (9, 7, 8, 9, 9)] + [(t, None, t) for t in (40, 30, 35, 50, 45)]
        results = iter([SandboxResult(stdout="", stderr="", nsjail_log="", exit_code=0, time_limit_hit=None,
                                      oom_killed=False, runtime_ms=runtime, signal=None, peak_memory_mb=3,
                                      wall_ms=200, driver_ms=driver, time_ms=judged, answer="1\n")
                        for runtime, driver, judged in timings])

        async def run(**_):
            return next(results)
        judge.sandbox.run = run
        request = parse_job_message(json.dumps({
            "jobId": "j1", "language": "python", "userCode": "", "driverCode": "", "task": "CALIBRATE",
            "testCases": [{"input": "", "expectedOutput": "1"}] * 2}))
        report = json.loads(asyncio.run(Calibrator(judge).run(
            request, get_language("python"), [], "", 30000, 1024, None)).to_json())
        for case in report["calibration"]["testcases"]:
            self.assertEqual(set(case), {"index", "verified", "samples", "time_ms_stats", "memory_mb_stats"})
            for sample in case["samples"]:
                self.assertEqual(set(sample), {"run", "driver_ms", "wall_ms", "time_ms", "memory_mb"})
        self.assertEqual(report["runtime_ms"], 30)   # the slowest test case's fastest run
        self.assertEqual(report["calibration"]["recommendation"]["reference_time_ms"], 97)


if __name__ == "__main__":
    unittest.main()
