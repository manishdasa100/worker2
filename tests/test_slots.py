"""
Seam A: two slots' executors, each pinned to its own CPU (SLOT_CPUS, default 1,2)
with its own jail uid, as a second slot would run in production.
    .venv/bin/python -m unittest tests.test_slots -v   (needs Docker and those CPUs; see executor_harness)

A worker runs one slot by default (ADR-0006). This test decides whether it may run
a second: running both slots at once must take at most 1.05 x the wall time of one
alone. A machine that can't run two fair slots fails it, and that is the point.
"""
import os
import sys
import time
import unittest
from concurrent.futures import ThreadPoolExecutor

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from tests.executor_harness import SLOT_CPUS, ExecutorContainer
from tests.test_executor import C_DRIVER, job

SPIN = ("int f(void) { volatile unsigned long s = 0;"
        " for (unsigned long i = 0; i < 4000000000UL; i++) s += i; return 42; }\n")
TOLERANCE = 0.15
MAX_SLOWDOWN = 1.05     # ADR-0006: a second slot may cost the first at most 5%
ROUNDS = 3


def spin():
    return job("c", SPIN, C_DRIVER, time_limit=5000)


def timed(executor, job):
    start = time.monotonic()
    response = executor.run_job(**job)
    return response, time.monotonic() - start


class TestTwoPinnedSlots(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cpus = SLOT_CPUS[:2]
        if len(cpus) < 2 or max(cpus) >= os.cpu_count():
            problem = f"needs two slot CPUs, has SLOT_CPUS={SLOT_CPUS} on {os.cpu_count()}"
            if "SLOT_CPUS" in os.environ:       # named for this machine: a skip would read as OK
                raise AssertionError(problem)
            raise unittest.SkipTest(problem)
        with ThreadPoolExecutor(2) as pool:      # each start runs a 1–2 minute self-test
            starting = [pool.submit(ExecutorContainer(cpu=cpu, docker_args=("-e", f"JAIL_UID={61001 + i}")).__enter__)
                        for i, cpu in enumerate(cpus)]
            cls.executors = []
            for future in starting:
                if future.exception() is None:
                    cls.executors.append(future.result())
                    cls.addClassCleanup(cls.executors[-1].__exit__)
            for future in starting:
                future.result()

    def test_the_same_job_on_both_slots_at_once_runs_concurrently_in_equal_time(self):
        # Summed over rounds: a single run's CPU time is noisy on a shared host.
        solo_wall, pair_wall, runtimes = 0, 0, [0, 0]
        for _ in range(ROUNDS):
            solo, wall = timed(self.executors[0], spin())
            self.assertEqual(solo["report"]["status_code"], "ACC", solo)
            solo_wall += wall
            with ThreadPoolExecutor(2) as pool:
                both = list(pool.map(lambda executor: timed(executor, spin()), self.executors))
            for i, (response, wall) in enumerate(both):
                self.assertEqual(response["report"]["status_code"], "ACC", response)
                runtimes[i] += response["report"]["runtime_ms"]
            pair_wall += max(wall for _, wall in both)

        # Sharing one core, each would take about twice as long.
        self.assertLessEqual(pair_wall, MAX_SLOWDOWN * solo_wall, (solo_wall, pair_wall))
        self.assertLessEqual(abs(runtimes[0] - runtimes[1]), TOLERANCE * max(runtimes), runtimes)


if __name__ == "__main__":
    unittest.main()
