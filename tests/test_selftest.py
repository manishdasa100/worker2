"""
Seam A: the containment self-test, read back through `ready`, on a healthy
executor and on ones deliberately weakened or broken.
    .venv/bin/python -m unittest tests.test_selftest -v   (needs Docker; see executor_harness)

Each class starts its own containers, and each container runs a full self-test
before it answers. A dev box too noisy for timing_spread's 5% sets
TIMING_SPREAD_PERCENT for the run (README).
"""
import os
import sys
import tempfile
import time
import unittest
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from tests.executor_harness import ROOT, ExecutorContainer
from tests.test_executor import python_job

KILLS = {f"seccomp_kills_{s}" for s in ("ptrace", "unshare", "mount", "chroot", "bpf", "keyctl")}
RUN_CHECKS = {"overhead", "memory_limit", "cpu_time_limit", "cpu_kill_latency", "wall_time_limit",
              "pids_limit", "output_limit", *KILLS, "no_fork_in_run_phase", "no_sockets", "x32_abi_blocked", "io_uring_blocked",
              "ioctl_high_bits_blocked", "no_capabilities", "default_action_denies_unlisted",
              "filesystem_isolation", "host_clock"}
COMPILE_CHECKS = {*(f"compile_{k}" for k in KILLS), "compile_no_sockets",
                  "compile_x32_abi_blocked", "compile_io_uring_blocked", "compile_ioctl_high_bits_blocked",
                  "compile_no_capabilities", "compile_default_action_denies_unlisted",
                  "compile_filesystem_isolation", "compile_fork_bounded"}
SMOKE_CHECKS = {f"smoke_{language}" for language in
                ("python", "cpp", "java", "c", "go", "javascript", "rust")}
TIMING_CHECKS = {"timing_spread", "speed_baseline", "dedicated_core"}
ACCEPTED = python_job("def f():\n    return 42\n")
SLEEPS = python_job("import time\ndef f():\n    time.sleep(2)\n    return 42\n", time_limit=2000)


def failing(report):
    return {c["name"] for c in report["checks"] if not c["ok"]}


def speed_baseline(report):
    return next(c["detail"] for c in report["checks"] if c["name"] == "speed_baseline")


class ExecutorCase(unittest.TestCase):
    docker_args = ()
    require_ready = False

    @classmethod
    def setUpClass(cls):
        cls.executor = ExecutorContainer(docker_args=cls.docker_args, require_ready=cls.require_ready).__enter__()

    @classmethod
    def tearDownClass(cls):
        cls.executor.__exit__()

    def assertRefused(self):
        response = self.executor.run_job(**ACCEPTED)
        self.assertEqual(response["status"], "NOT_READY", response)
        self.assertIn("not ready", response["error"])


class TestHealthyExecutor(ExecutorCase):
    # Short, so a repeat lands within the test.
    docker_args = ("-e", "SELF_TEST_INTERVAL_S=5")

    def test_every_check_passes_or_is_not_applicable(self):
        report = self.executor.ready()
        self.assertTrue(report["ready"], failing(report))
        self.assertTrue(report["ran_at"])
        self.assertEqual({c["name"] for c in report["checks"]},
                         RUN_CHECKS | COMPILE_CHECKS | SMOKE_CHECKS | TIMING_CHECKS)
        for check in report["checks"]:
            with self.subTest(check=check["name"]):
                self.assertTrue(check["ok"], check)
                if check["name"] == "speed_baseline":    # no SPEED_BASELINE_MS, as in local dev
                    self.assertTrue(check.get("not_applicable"), check)
                if check.get("not_applicable"):
                    self.assertNotIn(check["name"], SMOKE_CHECKS | {"overhead", "no_fork_in_run_phase",
                                                                    "timing_spread", "dedicated_core"})

    def test_the_report_carries_the_benchmarks_judged_times(self):
        timing = self.executor.ready()["timing"]
        self.assertLessEqual(timing["fastest_ms"], timing["median_ms"], timing)
        self.assertLessEqual(timing["median_ms"], timing["slowest_ms"], timing)
        self.assertGreater(timing["fastest_ms"], 100, timing)       # a loop of about 300 ms
        self.assertIsNone(timing["baseline_ms"])
        self.assertTrue(timing["ran_at"])

    def test_a_hog_on_the_core_takes_the_executor_out_until_the_timing_checks_pass_again(self):
        ran_at = self.executor.ready()["ran_at"]
        with self.executor.hog():
            report = self.next_timing_run()
            self.assertFalse(report["ready"])
            self.assertIn("dedicated_core", failing(report))
            self.assertLessEqual(failing(report), TIMING_CHECKS)
            self.assertRefused()
        report = self.next_timing_run()
        self.assertTrue(report["ready"], failing(report))
        self.assertEqual(self.executor.run_job(**ACCEPTED)["report"]["status_code"], "ACC")
        # Only the timing checks ran again: the full self-test's time stays.
        self.assertEqual(report["ran_at"], ran_at)

    def next_timing_run(self):
        """The report of the second timing run to end after this call, which started after it."""
        deadline = time.monotonic() + 180
        runs = [self.executor.ready()["timing"]]    # None after a run that aborted
        while len(runs) < 3:
            self.assertLess(time.monotonic(), deadline, "the timing checks did not run again")
            time.sleep(1)
            report = self.executor.ready()
            if report["timing"] != runs[-1]:        # each run has its own ran_at
                runs.append(report["timing"])
        return report


class TestHostClock(ExecutorCase):
    """The harness serves the clock with the consumer's code; these tests take it away."""
    # A container that is not ready for another reason (cpu_kill_latency on a slow dev box)
    # would make every test here fail. This makes it one setUpClass error that names the check.
    require_ready = True

    def tearDown(self):
        if self.executor.clock is None:
            self.executor.serve_clock()
        deadline = time.monotonic() + 30
        while not (report := self.executor.ready())["ready"]:
            self.assertLess(time.monotonic(), deadline, f"not ready again once the clock is back: {failing(report)}")
            time.sleep(0.5)

    def test_a_clock_that_does_not_answer_or_is_gone_makes_the_executor_not_ready(self):
        with self.executor.stop_clock():     # holds the clock's place, never answers
            report = self.executor.ready()
            self.assertFalse(report["ready"])
            self.assertEqual(failing(report), {"host_clock"})
        report = self.executor.ready()
        self.assertEqual(failing(report), {"host_clock"})
        self.assertRefused()

    def test_a_job_that_loses_the_clock_mid_run_is_a_worker_failure(self):
        with ThreadPoolExecutor(1) as pool:
            running = pool.submit(self.executor.run_job, **SLEEPS)
            time.sleep(1)
            self.executor.stop_clock().close()
            response = running.result()
        self.assertEqual(response["status"], "FAILED", response)
        self.assertIn("host clock", response["error"])


class TestClockLostInATimingRun(ExecutorCase):
    INTERVAL_S = 60     # long enough that the scheduled run can't pass for the retry
    docker_args = ("-e", f"SELF_TEST_INTERVAL_S={INTERVAL_S}")
    require_ready = True

    def test_the_run_goes_again_once_the_clock_is_back_not_an_interval_later(self):
        timing = self.executor.ready()["timing"]
        # The next run starts INTERVAL_S after this one ended; it takes about 9 s.
        ends = datetime.fromisoformat(timing["ran_at"]).timestamp()
        time.sleep(max(0, ends + self.INTERVAL_S + 3 - time.time()))
        silent = self.executor.stop_clock()
        time.sleep(2)       # past CLOCK_TIMEOUT_S, so a reading in the run fails
        silent.close()
        self.executor.serve_clock()
        deadline = time.monotonic() + 30
        while not ((report := self.executor.ready())["ready"] and report["timing"] != timing):
            self.assertLess(time.monotonic(), deadline, f"no timing run passed since the drop: {failing(report)}")
            time.sleep(0.5)


class TestWeakenedRunPolicy(ExecutorCase):
    """fork allowed and the default action ALLOW, in the run phase only."""

    @classmethod
    def setUpClass(cls):
        with open(os.path.join(ROOT, "sandbox", "run.kafel")) as f:
            policy = f.read()
        weakened = (policy.replace("ERRNO(11) { fork, vfork, clone }", "ALLOW { fork, vfork, clone }")
                          .replace("\nDEFAULT ERRNO(38)", "\nDEFAULT ALLOW"))
        cls.policy_dir = tempfile.mkdtemp(prefix="policy-")
        path = os.path.join(cls.policy_dir, "run.kafel")
        with open(path, "w") as f:
            f.write(weakened)
        os.chmod(cls.policy_dir, 0o755)
        os.chmod(path, 0o644)
        # A short interval, so the full self-test's retry lands within the test.
        cls.docker_args = ("-v", f"{path}:/opt/executor/sandbox/run.kafel:ro", "-e", "SELF_TEST_INTERVAL_S=5")
        super().setUpClass()

    @classmethod
    def tearDownClass(cls):
        super().tearDownClass()
        os.unlink(os.path.join(cls.policy_dir, "run.kafel"))
        os.rmdir(cls.policy_dir)

    def test_the_matching_checks_fail_and_the_executor_is_not_ready(self):
        report = self.executor.ready()
        self.assertFalse(report["ready"])
        # Exactly these: the policy loaded (every other run check passed) and
        # compile.kafel is intact.
        self.assertEqual(failing(report), {"no_fork_in_run_phase", "default_action_denies_unlisted"})

    def test_the_full_self_test_runs_again_until_it_passes(self):
        first = self.executor.ready()["ran_at"]
        deadline = time.monotonic() + 300
        # ran_at moves only with a full run: a timing run keeps it.
        while (report := self.executor.ready())["ran_at"] == first:
            self.assertLess(time.monotonic(), deadline, "the full self-test did not run again")
            time.sleep(2)
        self.assertEqual(failing(report), {"no_fork_in_run_phase", "default_action_denies_unlisted"})

    def test_jobs_are_refused(self):
        self.assertRefused()


class TestSpeedBaseline(unittest.TestCase):
    """
    SPEED_BASELINE_MS against the median a first executor measured. Each case starts
    an executor of its own, after the one before, on the same core. A box that drifts
    past the 5% between two of them fails the first test, which is what the check is for.
    """

    @classmethod
    def setUpClass(cls):
        with ExecutorContainer() as executor:
            cls.median = executor.ready()["timing"]["median_ms"]

    def started_with(self, baseline):
        with ExecutorContainer(docker_args=("-e", f"SPEED_BASELINE_MS={baseline}"), require_ready=False) as executor:
            return executor.ready()

    def test_a_baseline_at_the_measured_median_is_ready(self):
        report = self.started_with(self.median)
        self.assertNotIn("speed_baseline", failing(report), speed_baseline(report))
        self.assertTrue(report["ready"], [c for c in report["checks"] if not c["ok"]])
        self.assertEqual(report["timing"]["baseline_ms"], self.median)

    def test_half_or_double_it_is_not_ready_and_says_both_numbers(self):
        for baseline in (self.median // 2, self.median * 2):
            with self.subTest(baseline=baseline):
                report = self.started_with(baseline)
                self.assertFalse(report["ready"])
                self.assertIn("speed_baseline", failing(report), report["timing"])
                detail = speed_baseline(report)
                self.assertIn(f"median {report['timing']['median_ms']} ms", detail)
                self.assertIn(f"baseline {baseline} ms", detail)


class TestMissingToolchain(ExecutorCase):
    docker_args = ("-e", "JAVA_PATH=/opt/missing/bin/java")

    def test_the_languages_smoke_test_fails_and_the_executor_is_not_ready(self):
        report = self.executor.ready()
        self.assertFalse(report["ready"])
        self.assertEqual(failing(report), {"smoke_java"})

    def test_jobs_are_refused(self):
        self.assertRefused()


if __name__ == "__main__":
    unittest.main()
