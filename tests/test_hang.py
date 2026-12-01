"""
Seam A: an executor that stops answering (ticket 28), in a real container under runsc,
run under production's restart policy.
    .venv/bin/python -m unittest tests.test_hang -v   (needs Docker, and Redis in .env.dev as for Seam B)

Each fault is made from outside the executor's code, as the spec allows (28):
  * A blocked event loop: nsjail's log is swapped for a FIFO mid-jail, so the
    executor's own read of it blocks. Its progress timer logs every thread's stack
    and exits, and the restart policy starts it again.
  * A wedged container: `docker pause` mid-job. A real consumer gives the job up
    after MISSED_READY_CHECKS ready checks, then delivers it again once the
    executor answers.
"""
import asyncio
import json
import os
import subprocess
import sys
import time
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import consumer
from tests.executor_harness import ExecutorContainer
from tests.test_consumer import ConsumerCase, b64, until
from tests.test_executor import F_DRIVER, python_job

executor = None


def setUpModule():
    global executor
    executor = ExecutorContainer(restart=True, docker_args=("-e", "SELF_TEST_INTERVAL_S=86400")).__enter__()


def tearDownModule():
    executor.__exit__()


# Swap the run-phase nsjail's log for a FIFO once nsjail has written to it (so it has it
# open). The executor reads the log with a plain open(), which waits for a writer.
BLOCK_ON_NSJAIL_LOG = r'''
import os, time
deadline = time.monotonic() + 60
while time.monotonic() < deadline:
    for pid in filter(str.isdigit, os.listdir("/proc")):
        try:
            with open(f"/proc/{pid}/cmdline", "rb") as f:
                argv = f.read().split(b"\0")
        except OSError:
            continue
        if argv[0].endswith(b"nsjail") and b"/opt/executor/sandbox/run.cfg" in argv:
            log = argv[argv.index(b"--log") + 1].decode()
            while not os.path.getsize(log):
                time.sleep(0.01)
            os.unlink(log)
            os.mkfifo(log)
            raise SystemExit(0)
    time.sleep(0.01)
raise SystemExit("no run-phase nsjail started")
'''


SLEEPS_3_S = "import time\ndef f():\n    time.sleep(3)\n    return 42\n"


class TestBlockedEventLoop(unittest.TestCase):
    def test_the_executor_logs_every_stack_exits_and_restarts(self):
        restarts = executor.restarts()
        blocker = subprocess.Popen(["docker", "exec", executor.container, "python3", "-c", BLOCK_ON_NSJAIL_LOG])
        # 333 ms x 3 = 999 ms enforced: the jail's outer timeout is 14 s, the bound the
        # executor's own timer adds to (README).
        started = time.monotonic()
        with self.assertRaises(ConnectionError):
            executor.run_job(**python_job("import time\ndef f():\n    time.sleep(60)\n", time_limit=333))
        self.assertLess(time.monotonic() - started, 45)
        self.assertEqual(blocker.wait(10), 0)
        self.assertRegex(executor.logs(), r"Thread 0x[0-9a-f]+ \(most recent call first\)")    # the stacks

        executor.wait_until_ready()
        self.assertEqual(executor.restarts(), restarts + 1)
        response = executor.run_job(**python_job("def f():\n    return 42\n"))
        self.assertEqual(response["report"]["status_code"], "ACC", response)


async def docker(verb):
    await asyncio.to_thread(subprocess.run, ["docker", verb, executor.container], check=True, capture_output=True)


class TestWedgedContainer(ConsumerCase):
    stubbed = False
    autoclaim_min_idle_ms = 300

    async def asyncSetUp(self):
        executor.stop_clock().close()           # the consumer serves it, as in production
        self.addCleanup(executor.serve_clock)   # once the consumer has stopped
        self.sockets = [executor.socket]
        await super().asyncSetUp()

    async def test_its_job_is_delivered_again_after_the_missed_ready_checks(self):
        job_id = f"job-paused-{os.urandom(4).hex()}"
        self.submit(json.dumps({
            "jobId": job_id, "language": "python", "userCode": b64(SLEEPS_3_S), "driverCode": b64(F_DRIVER),
            "task": "SUBMIT_CODE", "timeLimit": 2000, "memoryLimit": 64,
            "testCases": [{"input": "", "expectedOutput": "42"}]}))
        await until(lambda: self.pending() == 1)
        await asyncio.sleep(1.5)                # compiled, and into the sleep
        checks, timeout = self.config.missed_ready_checks, consumer.READY_TIMEOUT_S
        await docker("pause")
        try:
            with self.assertLogs("consumer", "ERROR") as logged:
                paused = time.monotonic()
                await until(lambda: any("stopped answering ready" in line for line in logged.output),
                            timeout=(checks + 2) * timeout)
            # A check in flight when the pause began may be the first miss.
            self.assertGreaterEqual(time.monotonic() - paused, (checks - 1) * timeout)
            self.assertFalse(self.r.exists(self.config.redis.result_stream_key))
        finally:
            await docker("unpause")

        # Its first run's connection is closed, so a result can only come from a second run.
        result = await self.result(job_id, timeout=60)
        self.assertEqual(json.loads(result["execution_report"])["status_code"], "ACC", result)
