"""
Seam B: the consumer against real Redis, playing the backend on suffixed keys,
with stub executors in place of real ones.
    .venv/bin/python -m unittest tests.test_consumer -v   (needs .env.dev pointing at a Redis)
"""
import asyncio
import base64
import dataclasses
import json
import os
import shutil
import signal
import subprocess
import sys
import tempfile
import time
import unittest
import urllib.request

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import redis as redis_client
from prometheus_client.parser import text_string_to_metric_families

import consumer
from config import load_config
from consumer import Consumer
from redis_io import RedisTransport
from tests.stub_executor import StubExecutor, accepted, crash, wedge

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def b64(s): return base64.b64encode(s.encode()).decode()


def job_body(job_id, **extra):
    return json.dumps({**extra,
        "jobId": job_id, "language": "python",
        "userCode": b64("def add(a,b):\n    return a+b\n"),
        "driverCode": b64("from solution import add\na,b=map(int,input().split())\nprint(add(a,b))\n"),
        "task": "SUBMIT_CODE", "timeLimit": 2000, "memoryLimit": 128,
        "testCases": [{"input": "3 4", "expectedOutput": "7"}],
    })


def seam_b_config(slots=1):
    config = load_config(env_file=os.path.join(ROOT, ".env.dev"))
    suffix = f":seam-b:{os.getpid()}:{time.monotonic_ns()}"
    config.redis.stream_key += suffix
    config.redis.consumer_group = "workers-test"
    config.redis.consumer_name = "consumer-test"
    config.redis.result_stream_key += suffix
    config.redis.heartbeat_key += suffix
    config.redis.block_ms = 100
    config.redis.autoclaim_min_idle_ms = 60000
    config.redis.heartbeat_interval = 0             # ask executors and beat every loop cycle
    config.redis.heartbeat_ttl = 2
    config.metrics_port = 0                         # any free port
    sockets_dir = tempfile.mkdtemp(prefix="seam-b-")    # short: AF_UNIX paths max out at 108 bytes
    config.executor_sockets = [os.path.join(sockets_dir, f"slot{i}.sock") for i in range(slots)]
    return config, sockets_dir


def redis_for(config):
    return redis_client.Redis(host=config.redis.host, port=config.redis.port,
                              username=config.redis.username or None,
                              password=config.redis.password or None, decode_responses=True)


class ConsumerCase(unittest.IsolatedAsyncioTestCase):
    """Runs a consumer on throwaway keys against `slots` stub executors (none listening if not `stubbed`)."""
    slots = 1
    stubbed = True
    sockets = ()                        # real executors' sockets, in place of the stubs' (test_hang)
    unready = ()                        # indexes of stubs that start out not ready
    autoclaim_min_idle_ms = 60000

    async def asyncSetUp(self):
        self.config, sockets_dir = seam_b_config(self.slots)
        self.config.executor_sockets = list(self.sockets) or self.config.executor_sockets
        self.config.redis.autoclaim_min_idle_ms = self.autoclaim_min_idle_ms
        self.addCleanup(shutil.rmtree, sockets_dir, True)
        self.r = redis_for(self.config)
        self.addCleanup(self.r.close)
        self.addCleanup(self.r.delete, self.config.redis.stream_key,
                        self.config.redis.result_stream_key, self.config.redis.heartbeat_key)
        self.stubs = []
        for i, path in enumerate(self.config.executor_sockets if self.stubbed else ()):
            stub = await StubExecutor(path, ready=i not in self.unready).__aenter__()
            self.addAsyncCleanup(stub.__aexit__)
            self.stubs.append(stub)
        self.consumer = Consumer(self.config)
        self.runner = asyncio.create_task(self.consumer.start())

        async def stop():
            self.consumer._handle_shutdown()
            await asyncio.wait_for(self.runner, 10)
        self.addAsyncCleanup(stop)
        await until(lambda: self.r.exists(self.config.redis.stream_key))   # group created

    def submit(self, body) -> str:
        return self.r.xadd(self.config.redis.stream_key, {"body": body})

    async def result(self, job_id, timeout=10.0) -> dict:
        found = []

        def published():
            found[:] = [json.loads(f["body"]) for _, f in self.r.xrange(self.config.redis.result_stream_key)
                        if json.loads(f["body"])["job_id"] == job_id]
            return found
        await until(published, timeout)
        return found[0]

    def pending(self) -> int:
        return self.r.xpending(self.config.redis.stream_key, self.config.redis.consumer_group)["pending"]

    def beating(self) -> bool:
        return bool(self.r.exists(self.config.redis.heartbeat_key))

    def metrics(self) -> dict:
        """What the consumer's metrics endpoint shows now: {(sample name, frozenset of its labels): value}."""
        url = f"http://127.0.0.1:{self.consumer.metrics_port}/metrics"
        with urllib.request.urlopen(url, timeout=5) as response:
            text = response.read().decode()
        return {(sample.name, frozenset(sample.labels.items())): sample.value
                for family in text_string_to_metric_families(text) for sample in family.samples}

    def value(self, name, **labels):
        """One sample's value on the endpoint now; None if it isn't there."""
        return self.metrics().get((name, frozenset(labels.items())))


async def until(condition, timeout=10.0):
    deadline = time.monotonic() + timeout
    while not condition():
        if time.monotonic() > deadline:
            raise AssertionError("condition not met in time")
        await asyncio.sleep(0.02)


class TestHostClock(ConsumerCase):
    async def test_each_slot_gets_a_clock_connection_that_reopens_after_a_drop(self):
        stub = self.stubs[0]
        await until(lambda: stub.clocks)
        self.assertIsInstance(await stub.read_clock(), int)
        self.assertIsInstance(await stub.read_clock(), int)
        stub.drop_clock()
        await until(lambda: len(stub.clocks) == 2)
        self.assertIsInstance(await stub.read_clock(), int)

    async def test_a_line_that_is_not_a_single_newline_closes_it(self):
        stub = self.stubs[0]
        await until(lambda: stub.clocks)
        self.assertEqual(await stub.send_clock(b'{"method": "run_job"}\n'), b"")
        await until(lambda: len(stub.clocks) == 2)      # and a new one opens
        self.assertIsInstance(await stub.read_clock(), int)

    async def test_a_clock_process_that_dies_is_started_again(self):
        stub = self.stubs[0]
        await until(lambda: stub.clocks)
        pid = stub.clock_pid()
        self.assertNotEqual(pid, os.getpid(), "the clock is served from the consumer's own process")
        os.kill(pid, signal.SIGKILL)
        await until(lambda: len(stub.clocks) == 2)
        self.assertIsInstance(await stub.read_clock(), int)


PREFIX = "codinglemons_worker_"


class TestMetrics(ConsumerCase):
    async def test_the_endpoint_exposes_every_series_with_its_labels_after_a_few_jobs(self):
        stub, slot = self.stubs[0], self.config.executor_sockets[0]
        stub.checks = [{"name": "seccomp_kills_ptrace", "ok": True, "detail": ""},
                       {"name": "speed_baseline", "ok": True, "not_applicable": True, "detail": ""}]
        python = dict(language="python", task="SUBMIT_CODE")
        before = self.metrics()

        def added(name, **labels):
            key = (name, frozenset(labels.items()))
            return self.metrics().get(key, 0) - before.get(key, 0)

        release = asyncio.Event()

        async def held(job):
            await release.wait()
            return accepted(job)
        stub.reply = held
        self.submit(job_body("job-metrics-held"))
        await until(lambda: stub.jobs)
        self.submit(job_body("job-metrics-queued"))
        await until(lambda: self.value(PREFIX + "stream_length") == 2)      # one in flight, one waiting
        self.assertEqual(self.value(PREFIX + "stream_pending"), 1)
        self.assertEqual(self.value(PREFIX + "slots_busy"), 1)
        self.assertEqual(self.value(PREFIX + "slots"), 1)

        release.set()
        for job_id in ("job-metrics-held", "job-metrics-queued"):
            await self.result(job_id)
        stub.reply = lambda job: {"status": "FAILED", "error": "Language 'cobol' is not supported"}
        self.submit(job_body("job-metrics-failed"))
        await self.result("job-metrics-failed")

        await until(lambda: self.value(PREFIX + "slots_busy") == 0 and self.value(PREFIX + "stream_length") == 0)
        self.assertEqual(self.value(PREFIX + "stream_pending"), 0)
        self.assertEqual(added(PREFIX + "jobs_total", **python, status="COMPLETED", verdict="ACC"), 2)
        self.assertEqual(added(PREFIX + "jobs_total", **python, status="FAILED", verdict=""), 1)
        self.assertEqual(added(PREFIX + "job_duration_seconds_count", **python), 3)
        self.assertEqual(added(PREFIX + "compile_duration_seconds_count", language="python"), 2)
        self.assertAlmostEqual(added(PREFIX + "compile_duration_seconds_sum", language="python"), 0.5)
        self.assertEqual(self.value(PREFIX + "slot_ready", slot=slot), 1)
        self.assertEqual(self.value(PREFIX + "self_test_check_status", slot=slot, check="seccomp_kills_ptrace"), 1)
        self.assertEqual(self.value(PREFIX + "self_test_check_status", slot=slot, check="speed_baseline"), -1)
        self.assertIsNotNone(self.value(PREFIX + "redis_errors_total"))

    async def test_a_failing_check_shows_as_failed_and_its_slot_as_not_ready(self):
        stub, slot = self.stubs[0], self.config.executor_sockets[0]
        stub.checks = [{"name": "timing_spread", "ok": True, "detail": ""}]
        await until(lambda: self.value(PREFIX + "self_test_check_status", slot=slot, check="timing_spread") == 1
                    and self.value(PREFIX + "slot_ready", slot=slot) == 1)

        stub.checks = [{"name": "timing_spread", "ok": False, "detail": "the median is 20% above the fastest"}]
        stub.ready = False
        await until(lambda: self.value(PREFIX + "self_test_check_status", slot=slot, check="timing_spread") == 0
                    and self.value(PREFIX + "slot_ready", slot=slot) == 0)

    async def test_redis_errors_are_counted(self):
        before = self.value(PREFIX + "redis_errors_total")
        self.r.set(self.config.redis.result_stream_key, "not a stream")   # XADD fails: WRONGTYPE
        self.submit(job_body("job-unpublishable"))
        await until(lambda: self.value(PREFIX + "redis_errors_total") >= before + 3)    # each of the 3 attempts


class TestPublishing(ConsumerCase):
    async def test_a_job_is_run_on_the_executor_and_published_completed(self):
        self.submit(job_body("job-ok"))
        result = await self.result("job-ok")

        self.assertEqual({k: v for k, v in result.items() if k != "execution_report"},
                         {"job_id": "job-ok", "status": "COMPLETED", "worker_type": "GVISOR_WORKER"})
        self.assertEqual(json.loads(result["execution_report"])["status_code"], "ACC")
        sent = self.stubs[0].jobs[0]
        self.assertEqual((sent["job_id"], sent["user_code"]), ("job-ok", "def add(a,b):\n    return a+b\n"))
        self.assertNotIn("stream_id", sent)                 # Redis stays on the consumer's side
        await until(lambda: self.pending() == 0 and self.r.xlen(self.config.redis.stream_key) == 0)
        self.assertTrue(self.r.exists(self.config.redis.heartbeat_key))

    async def test_the_checker_reaches_the_executor_and_per_test_fields_reach_the_backend(self):
        outcome = {"index": 0, "status": "FAILED", "time_ms": 7, "reason": "exit code 1"}
        self.stubs[0].reply = lambda job: {"status": "COMPLETED", "report": {
            "execution_id": job["job_id"], "status_code": "WA", "failed_testcase": outcome}}
        checker = {"mode": "float", "absEpsilon": 0.001}
        self.submit(job_body("job-checker", checker=checker))
        result = await self.result("job-checker")

        self.assertEqual(self.stubs[0].jobs[0]["checker"], checker)
        self.assertEqual(json.loads(result["execution_report"])["failed_testcase"], outcome)

    async def test_an_executor_worker_failure_is_published_failed_with_its_error(self):
        self.stubs[0].reply = lambda job: {"status": "FAILED", "error": "Language 'cobol' is not supported"}
        self.submit(job_body("job-failed"))
        result = await self.result("job-failed")

        self.assertEqual(result, {"job_id": "job-failed", "status": "FAILED", "worker_type": "GVISOR_WORKER",
                                  "error": "Language 'cobol' is not supported"})
        await until(lambda: self.pending() == 0)

    async def test_a_malformed_entry_is_published_failed_with_an_error(self):
        self.submit(json.dumps({"jobId": "job-malformed", "language": "python"}))
        result = await self.result("job-malformed")

        self.assertEqual(result["status"], "FAILED")
        self.assertIn("malformed", result["error"])
        self.assertEqual(self.stubs[0].jobs, [])
        await until(lambda: self.pending() == 0)


class TestAtLeastOnce(ConsumerCase):
    async def test_a_publish_failure_leaves_the_job_unacked(self):
        self.r.set(self.config.redis.result_stream_key, "not a stream")   # XADD fails: WRONGTYPE
        self.submit(job_body("job-unpublished"))
        await until(lambda: self.stubs[0].jobs)
        await asyncio.sleep(4)          # publish retries back off 1 s + 2 s

        self.assertEqual(self.pending(), 1)
        self.assertEqual(self.r.xlen(self.config.redis.stream_key), 1)


class TestOneSlotNotReady(ConsumerCase):
    slots = 2
    unready = (1,)

    async def test_only_slots_whose_executor_reports_ready_get_work(self):
        for i in range(3):
            self.submit(job_body(f"job-ready-{i}"))
        for i in range(3):
            self.assertEqual((await self.result(f"job-ready-{i}"))["status"], "COMPLETED")

        self.assertEqual(len(self.stubs[0].jobs), 3)
        self.assertEqual(self.stubs[1].jobs, [])
        self.assertTrue(self.beating())


class TestReadiness(ConsumerCase):
    slots = 2

    async def test_with_no_slot_ready_the_heartbeat_lapses_and_no_job_is_read(self):
        await until(self.beating)
        for stub in self.stubs:
            stub.ready = False
        await asyncio.sleep(0.3)        # a cycle in flight may still read
        self.submit(job_body("job-waits"))
        await until(lambda: not self.beating(), timeout=5)     # heartbeat_ttl 2 s
        self.assertEqual(self.pending(), 0)
        self.assertEqual([j for stub in self.stubs for j in stub.jobs], [])

        self.stubs[1].ready = True
        self.assertEqual((await self.result("job-waits"))["status"], "COMPLETED")
        self.assertTrue(self.beating())
        self.assertEqual(len(self.stubs[1].jobs), 1)

    async def test_a_job_refused_as_not_ready_is_left_unacked(self):
        for stub in self.stubs:
            stub.reply = lambda job: {"status": "NOT_READY", "error": "executor not ready: no_sockets"}
        self.submit(job_body("job-refused"))
        await until(lambda: any(stub.jobs for stub in self.stubs))
        await asyncio.sleep(0.5)

        self.assertEqual(self.pending(), 1)
        self.assertFalse(self.r.exists(self.config.redis.result_stream_key))


class TestCrashedExecutor(ConsumerCase):
    autoclaim_min_idle_ms = 300

    async def test_a_slot_whose_executor_crashed_takes_no_work_until_it_reports_ready(self):
        def crash_and_restart(job):
            self.stubs[0].ready = False         # restarting: self-testing again
            crash(job)
        self.stubs[0].reply = crash_and_restart
        self.submit(job_body("job-crashed"))
        await until(lambda: self.stubs[0].jobs)
        self.stubs[0].reply = accepted
        self.submit(job_body("job-next"))
        await asyncio.sleep(1)                  # many cycles, past the crashed job's min idle

        self.assertEqual(len(self.stubs[0].jobs), 1)
        self.assertEqual(self.pending(), 1)

        self.stubs[0].ready = True
        for job_id in ("job-crashed", "job-next"):
            self.assertEqual((await self.result(job_id))["status"], "COMPLETED")


class TestWedgedExecutor(ConsumerCase):
    autoclaim_min_idle_ms = 300

    async def test_a_busy_slot_that_stops_answering_ready_is_failed_and_its_job_delivered_again(self):
        stub = self.stubs[0]
        stub.reply = wedge
        self.submit(job_body("job-wedged"))
        await until(lambda: stub.jobs)
        wedged = time.monotonic()
        stub.reply = accepted
        checks, timeout = self.config.missed_ready_checks, consumer.READY_TIMEOUT_S
        # Each check waits the whole timeout for an answer that never comes.
        await until(lambda: stub.abandoned, timeout=(checks + 2) * timeout)
        self.assertGreaterEqual(time.monotonic() - wedged, checks * timeout)
        self.assertEqual(stub.abandoned, ["job-wedged"])

        await asyncio.sleep(2.5)        # past the keep-alive's 2 s, and many times the job's min idle
        entry, = self.r.xpending_range(self.config.redis.stream_key, self.config.redis.consumer_group, "-", "+", 1)
        self.assertGreater(entry["time_since_delivered"], 2000)    # nothing touches it now
        self.assertEqual(len(stub.jobs), 1)                         # the failed slot gets no work
        self.assertFalse(self.r.exists(self.config.redis.result_stream_key))

        stub.answering = True
        self.assertEqual((await self.result("job-wedged"))["status"], "COMPLETED")
        self.assertEqual([j["job_id"] for j in stub.jobs], ["job-wedged", "job-wedged"])

    async def test_a_job_that_wedges_its_executor_every_time_fails_on_its_third_delivery(self):
        stub = self.stubs[0]
        stub.reply = wedge
        self.submit(job_body("job-wedges"))
        for given_up in (1, 2):
            await until(lambda: len(stub.abandoned) == given_up,
                        timeout=(self.config.missed_ready_checks + 2) * consumer.READY_TIMEOUT_S)
            stub.answering = True       # restarted, and wedged again by the job's next delivery
        result = await self.result("job-wedges")

        self.assertEqual(result, {"job_id": "job-wedges", "status": "FAILED", "worker_type": "GVISOR_WORKER",
                                  "error": "retries exhausted"})
        self.assertEqual(len(stub.jobs), 2)                 # the third delivery is not run

    async def test_a_draining_consumer_gives_up_a_wedged_job_too_and_exits(self):
        stub = self.stubs[0]
        stub.reply = wedge
        self.submit(job_body("job-wedged-drain"))
        await until(lambda: stub.jobs)
        await until(self.beating)
        os.kill(os.getpid(), signal.SIGTERM)

        await asyncio.wait_for(self.runner, (self.config.missed_ready_checks + 2) * consumer.READY_TIMEOUT_S)
        self.assertEqual(stub.abandoned, ["job-wedged-drain"])
        self.assertEqual(self.pending(), 1)                     # for another worker to reclaim
        self.assertFalse(self.r.exists(self.config.redis.result_stream_key))


class TestExecutorUnreachable(ConsumerCase):
    stubbed = False

    async def test_no_job_is_read_and_there_is_no_heartbeat(self):
        self.submit(job_body("job-no-executor"))
        await asyncio.sleep(1)          # many block_ms cycles

        self.assertEqual(self.pending(), 0)
        self.assertFalse(self.beating())

    async def test_its_slot_shows_as_not_ready_with_no_checks(self):
        slot = self.config.executor_sockets[0]
        await until(lambda: self.value(PREFIX + "slot_ready", slot=slot) == 0)
        self.assertEqual([labels for name, labels in self.metrics()
                          if name == PREFIX + "self_test_check_status" and ("slot", slot) in labels], [])


class TestDeliveryLimit(ConsumerCase):
    autoclaim_min_idle_ms = 300         # redeliver a crashed job quickly

    async def test_a_job_that_crashes_its_executor_every_time_fails_on_its_third_delivery(self):
        failed = dict(language="python", task="SUBMIT_CODE", status="FAILED", verdict="")
        before = self.value(PREFIX + "jobs_total", **failed) or 0
        self.stubs[0].reply = crash
        self.submit(job_body("job-crashes"))
        result = await self.result("job-crashes")
        await until(lambda: self.value(PREFIX + "jobs_total", **failed) == before + 1)     # its own labels

        self.assertEqual(result, {"job_id": "job-crashes", "status": "FAILED", "worker_type": "GVISOR_WORKER",
                                  "error": "retries exhausted"})
        self.assertEqual(len(self.stubs[0].jobs), 2)        # the third delivery is not run
        await until(lambda: self.pending() == 0 and self.r.xlen(self.config.redis.stream_key) == 0)

    async def test_a_job_whose_executor_dies_mid_run_completes_on_redelivery(self):
        replies = [crash, accepted]
        self.stubs[0].reply = lambda job: replies.pop(0)(job)
        self.submit(job_body("job-redelivered"))
        result = await self.result("job-redelivered")

        self.assertEqual(result["status"], "COMPLETED")
        self.assertEqual(len(self.stubs[0].jobs), 2)
        await until(lambda: self.pending() == 0)


class TestDrain(ConsumerCase):
    slots = 2

    async def test_sigterm_publishes_the_jobs_in_flight_then_exits_without_reading_more(self):
        async def slow(job):
            await asyncio.sleep(1)
            return accepted(job)
        for stub in self.stubs:
            stub.reply = slow
        for i in range(4):
            self.submit(job_body(f"job-drain-{i}"))
        await until(lambda: all(stub.jobs for stub in self.stubs))

        os.kill(os.getpid(), signal.SIGTERM)
        await asyncio.wait_for(self.runner, 10)

        ran = [job["job_id"] for stub in self.stubs for job in stub.jobs]
        self.assertEqual(len(ran), 2)
        for job_id in ran:
            self.assertEqual((await self.result(job_id, timeout=0))["status"], "COMPLETED")
        self.assertEqual(self.pending(), 0)
        self.assertEqual(self.r.xlen(self.config.redis.stream_key), 2)      # left for other workers


class TestFreeSlots(ConsumerCase):
    slots = 2

    async def test_a_burst_stays_in_the_stream_while_every_slot_is_busy(self):
        async def slow(job):
            await asyncio.sleep(0.5)
            return {"status": "FAILED", "error": "slow stub"}
        for stub in self.stubs:
            stub.reply = slow
        burst = 6
        for i in range(burst):
            self.submit(job_body(f"burst-{i}"))

        most_claimed, unclaimed_when_full = 0, None
        deadline = time.monotonic() + 20
        while time.monotonic() < deadline and self.r.xlen(self.config.redis.result_stream_key) < burst:
            pending = self.pending()
            most_claimed = max(most_claimed, pending)
            if pending == self.slots and unclaimed_when_full is None:
                unclaimed_when_full = self.r.xlen(self.config.redis.stream_key) - pending
            await asyncio.sleep(0.05)

        self.assertEqual(most_claimed, self.slots)
        self.assertEqual(unclaimed_when_full, burst - self.slots)
        self.assertEqual(self.r.xlen(self.config.redis.result_stream_key), burst)
        self.assertTrue(all(stub.jobs for stub in self.stubs))      # both slots ran jobs


class TestTransportLimits(unittest.TestCase):
    """Reads and reclaims take no more than they are asked for (real Redis, no consumer loop)."""

    def setUp(self):
        self.config, sockets_dir = seam_b_config()
        shutil.rmtree(sockets_dir)
        self.r = redis_for(self.config)
        self.addCleanup(self.r.close)
        self.addCleanup(self.r.delete, self.config.redis.stream_key)

    def transport(self, **changes):
        t = RedisTransport(dataclasses.replace(self.config.redis, **changes))
        self.addCleanup(t.close)
        t.ensure_group()
        return t

    def test_reads_and_reclaims_take_at_most_what_they_ask_for(self):
        reader = self.transport(consumer_name="reader")
        rescuer = self.transport(consumer_name="rescuer", autoclaim_min_idle_ms=0)
        for i in range(5):
            self.submit_raw(f"limit-{i}")

        self.assertEqual(len(reader.consume(2)[0]), 2)
        self.assertEqual(len(reader.consume(1)[0]), 1)
        self.assertEqual(len(rescuer.consume(2)[0]), 2)
        key, group = self.config.redis.stream_key, self.config.redis.consumer_group
        self.assertEqual(self.r.xlen(key) - self.r.xpending(key, group)["pending"], 2)

    def test_reclaim_finds_a_stale_entry_wherever_it_sits_in_the_pending_list(self):
        rescuer = self.transport(consumer_name="rescuer", autoclaim_min_idle_ms=1000)
        key, group = self.config.redis.stream_key, self.config.redis.consumer_group
        ids = [self.submit_raw(f"scan-{i}") for i in range(12)]
        self.r.xreadgroup(group, "other", {key: ">"}, count=12)
        self.assertEqual(rescuer.consume(1)[0], [])     # nothing idle yet; the cursor moves past the first 10

        def only_stale(stale_id):
            time.sleep(1.2)
            self.r.xclaim(key, group, "other", min_idle_time=0, justid=True,
                          message_ids=[i for i in ids if i != stale_id])

        def reclaim():
            return [job.job_id for _ in range(3) for job in rescuer.consume(1)[0]]

        only_stale(ids[0])
        self.assertEqual(reclaim(), ["scan-0"])         # behind the cursor
        only_stale(ids[11])
        self.assertEqual(reclaim(), ["scan-11"])        # behind 11 live ones

    def submit_raw(self, job_id):
        return self.r.xadd(self.config.redis.stream_key, {"body": job_body(job_id)})


class TestLogs(unittest.IsolatedAsyncioTestCase):
    async def test_every_line_the_consumer_logs_is_json_with_the_job_id_where_there_is_one(self):
        config, sockets_dir = seam_b_config()
        self.addCleanup(shutil.rmtree, sockets_dir, True)
        r = redis_for(config)
        self.addCleanup(r.close)
        self.addCleanup(r.delete, config.redis.stream_key, config.redis.result_stream_key, config.redis.heartbeat_key)
        stub = await StubExecutor(config.executor_sockets[0]).__aenter__()
        self.addAsyncCleanup(stub.__aexit__)
        env = {**os.environ, "REDIS_STREAM_KEY": config.redis.stream_key, "REDIS_CONSUMER_GROUP": "workers-test",
               "REDIS_RESULT_STREAM_KEY": config.redis.result_stream_key,
               "REDIS_HEARTBEAT_KEY": config.redis.heartbeat_key, "REDIS_BLOCK_MS": "100",
               "REDIS_HEARTBEAT_INTERVAL": "1", "REDIS_HEARTBEAT_TTL": "3",
               "EXECUTOR_SOCKETS": config.executor_sockets[0], "METRICS_PORT": "0", "LOG_LEVEL": "INFO"}
        process = await asyncio.create_subprocess_exec(
            sys.executable, "main.py", "--env", "dev", cwd=ROOT, env=env,
            stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE)

        async def kill():
            if process.returncode is None:
                process.kill()
                await process.wait()
        self.addAsyncCleanup(kill)

        await until(lambda: r.exists(config.redis.stream_key), timeout=20)     # group created
        r.xadd(config.redis.stream_key, {"body": job_body("job-logged")})
        await until(lambda: r.exists(config.redis.result_stream_key), timeout=20)
        await until(lambda: stub.clocks)        # a clock process logs through the consumer too
        await asyncio.sleep(1)                  # its line crosses a pipe to the consumer first
        process.send_signal(signal.SIGTERM)
        out, err = await asyncio.wait_for(process.communicate(), 20)

        self.assertEqual(err.decode(), "")
        lines = [json.loads(line) for line in out.decode().splitlines()]
        for line in lines:
            self.assertLessEqual({"time", "level", "logger", "message"}, line.keys(), line)
        self.assertIn("Serving the host clock to " + config.executor_sockets[0],
                      [line["message"].split(" from ")[0] for line in lines])
        logged = [line for line in lines if line.get("job_id") == "job-logged"]
        self.assertIn("[job-logged] Pushing COMPLETED (status_code=ACC)", [line["message"] for line in logged])


class TestConsumerProcess(unittest.TestCase):
    def test_the_consumer_loads_no_judging_code(self):
        loaded = subprocess.run(
            [sys.executable, "-c", "import sys, main; print(' '.join(sys.modules))"],
            cwd=ROOT, check=True, capture_output=True, text=True).stdout.split()
        self.assertFalse({"judge", "sandbox", "cgroups", "calibrate", "languages"} & set(loaded))


if __name__ == "__main__":
    unittest.main()
