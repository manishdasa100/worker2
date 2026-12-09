"""
Consumer — the trusted, host-side half of the worker (ADR-0001).

Takes jobs from the queue only while a slot is free and ready, hands each to
its slot's executor over the run_job socket protocol (executor.py), publishes
the result, and acks. It holds the Redis credentials and runs no judging code:
everything Redis lives in RedisTransport, everything verdict in the executor.
This module is the control flow: readiness, liveness, slots, in-flight
keep-alive, draining, shutdown.

Host clock: from start to shutdown, a process per slot keeps a clock connection
open to its executor and answers its readings (host_clock.py, ADR-0006). A
process, not a thread: a thread waits for the GIL, and json.loads keeps it for
seconds on the largest response (ticket 31), past the executor's 1 s wait for a
reading. A clock process that dies is started again at the next slot check.

Readiness: every heartbeat_interval the consumer asks each slot's executor
`ready` (its latest self-test). Only ready slots get work, and the heartbeat
is refreshed only while at least one slot is ready. A slot whose executor
fails a job counts as not ready until it next answers ready, so a dead or
restarting executor can't drain the queue into unacked jobs. A live executor
answers `ready` during a job too, so a busy slot that misses
missed_ready_checks checks in a row is wedged (ticket 28): the consumer stops
waiting for its job, as for a closed connection, and fails the slot.

At-least-once: a job is acked only after its result is published. A publish
failure, or an executor that dies, can't be reached, answers nonsense, stops
answering or refuses the job as not ready, leaves the job unacked, and XAUTOCLAIM
redelivers it. Its third delivery is published FAILED, "retries exhausted"
(RedisTransport).

Metrics (ticket 17): Prometheus series on 127.0.0.1:METRICS_PORT, which Alloy
scrapes and sends to Grafana Cloud (monitoring/config.alloy). Slot readiness, the
self-test checks and the stream's backlog are refreshed at each slot check.
monitoring/alerts.yml alerts on a slot that stays not ready, or whose series is gone.
"""
import asyncio
import dataclasses
import json
import logging
import signal
import time
from typing import Optional

from prometheus_client import Counter, Gauge, Histogram, start_http_server

import host_clock
from config import WorkerConfig
from models import ExecutionRequest, RejectedEntry
from redis_io import RedisTransport

logger = logging.getLogger(__name__)

# One report: up to 50 test cases echoing their input and expected output (48 MiB
# at most) plus capped stdout and stderr (25 MiB), JSON-escaped at up to 2x.
# ponytail: up to 256 MiB buffered per slot.
MAX_RESPONSE_BYTES = 256 * 1024 * 1024
# `ready` is answered without waiting for a job, but it reads the host clock, behind
# any reading the job is taking: up to 3 readings of up to 1 s (executor.CLOCK_TIMEOUT_S).
# The slowest answer measured in the Seam A suites was 2.4 s, under a clock answering
# 0.8 s late (ticket 28). It delays the beat, so it stays well inside the heartbeat TTL.
READY_TIMEOUT_S = 5

# Redis errors are counted in redis_io.
JOBS = Counter("codinglemons_worker_jobs", "Results published, by status (COMPLETED or FAILED, a worker failure) "
               "and the verdict, the report's status_code (none for FAILED)", ["language", "task", "status", "verdict"])
JOB_SECONDS = Histogram("codinglemons_worker_job_duration_seconds",
                        "From handing a job to its executor to the executor's answer", ["language", "task"],
                        buckets=(0.25, 0.5, 1, 2, 5, 10, 20, 30, 60, 120, 300, 600))
COMPILE_SECONDS = Histogram("codinglemons_worker_compile_duration_seconds",
                            "A job's compile phase, wall time, as its executor reports it", ["language"],
                            buckets=(0.1, 0.25, 0.5, 1, 2, 4, 8, 15, 30, 60))
SLOTS = Gauge("codinglemons_worker_slots", "Slots: one per executor socket")
SLOTS_BUSY = Gauge("codinglemons_worker_slots_busy", "Slots holding a job")
SLOT_READY = Gauge("codinglemons_worker_slot_ready",
                   "1 while the slot gets work: its executor answered ready at the last check and hasn't failed since",
                   ["slot"])
SELF_TEST_CHECK = Gauge("codinglemons_worker_self_test_check_status",
                        "Each check of the slot's latest self-test: 1 passed, 0 failed, -1 not applicable. "
                        "None while its executor doesn't answer", ["slot", "check"])
STREAM_LENGTH = Gauge("codinglemons_worker_stream_length", "Entries in the submission stream not yet acked")
STREAM_PENDING = Gauge("codinglemons_worker_stream_pending", "Entries delivered to the group's consumers, not yet acked")


async def ask_executor(socket_path: str, message: dict) -> dict:
    """One request to the executor at socket_path; its one-line JSON response."""
    reader, writer = await asyncio.open_unix_connection(socket_path, limit=MAX_RESPONSE_BYTES)
    try:
        writer.write(json.dumps(message).encode() + b"\n")
        await writer.drain()
        line = await reader.readline()
    finally:
        writer.close()
    if not line:
        raise ConnectionError(f"executor at {socket_path} closed without answering")
    return json.loads(line)


async def run_job(socket_path: str, job: ExecutionRequest) -> dict:
    """Send one job to the executor at socket_path; return its response."""
    fields = dataclasses.asdict(job)
    del fields["stream_id"]          # Redis bookkeeping stays on the consumer's side
    response = await ask_executor(socket_path, {"method": "run_job", "job": fields})
    if response.get("status") == "NOT_READY":    # nothing ran: an executor failure, not a result
        raise ConnectionError(f"executor at {socket_path} refused the job: {response.get('error')}")
    return response


async def readiness(socket_path: str) -> Optional[dict]:
    """
    The executor at socket_path's `ready` report, as {"ready": whether its self-test passes,
    "checks": {name: 1 passed, 0 failed, -1 not applicable}}; None if it doesn't answer, or
    answers nonsense.
    """
    try:
        report = await asyncio.wait_for(ask_executor(socket_path, {"method": "ready"}), READY_TIMEOUT_S)
        return {"ready": report.get("ready") is True,
                "checks": {str(c["name"]): -1 if c.get("not_applicable") else int(c.get("ok") is True)
                           for c in report["checks"]}}
    except Exception as e:
        logger.debug("Executor at %s did not answer ready: %s", socket_path, e)
        return None


class Consumer:
    def __init__(self, config: WorkerConfig):
        self.config = config
        self.transport = RedisTransport(config.redis)
        self._running = True
        self._free_slots = list(config.executor_sockets)   # one executor socket per slot
        self._ready_slots: set = set()     # slots whose executor last answered ready
        self._failed_slots: set = set()    # slots whose executor failed since the last check began
        self._active_tasks: set = set()
        self._job_tasks: dict = {}         # busy slot -> its job's task, until the executor answers
        self._missed: dict = {}            # busy slot -> ready checks in a row it didn't answer
        self._last_check = float("-inf")   # -inf so the first cycle always checks
        self._clocks = host_clock.Clocks(config.executor_sockets)
        self._exported_checks: dict = {}   # slot -> the names of its checks on the metrics endpoint
        self.metrics_port: Optional[int] = None    # the endpoint's port, once started
        SLOTS.set(len(config.executor_sockets))
        SLOTS_BUSY.set_function(lambda: len(config.executor_sockets) - len(self._free_slots))
        for slot in config.executor_sockets:
            SLOT_READY.labels(slot=slot).set(0)     # until its first check: the alert counts on the series

    async def start(self) -> None:
        logger.info("Consumer starting (slots=%d, consumer=%s)",
                    len(self._free_slots), self.config.redis.consumer_name)
        self.transport.ensure_group()
        metrics_server, _ = start_http_server(self.config.metrics_port, addr="127.0.0.1")
        self.metrics_port = metrics_server.server_port
        try:
            self._clocks.start()
            await self._consume()
            await self._drain()
        finally:
            self._clocks.stop()     # only now: a job still running reads its clock
            metrics_server.shutdown()
            metrics_server.server_close()
        self.transport.close()

    async def _consume(self) -> None:
        """Take jobs until a shutdown signal, or until too many errors in a row."""
        loop = asyncio.get_running_loop()
        for sig in (signal.SIGTERM, signal.SIGINT):
            loop.add_signal_handler(sig, self._handle_shutdown)

        consecutive_errors = 0
        while self._running:
            try:
                await self._check_slots_and_beat()

                slots = [s for s in self._free_slots if s in self._ready_slots]
                if not slots:
                    # Leave jobs in the stream for other workers. Waking every
                    # block_ms keeps the beat cycle validate_config assumes.
                    if self._active_tasks:
                        await asyncio.wait(self._active_tasks, timeout=self.config.redis.block_ms / 1000,
                                           return_when=asyncio.FIRST_COMPLETED)
                    else:       # every free slot's executor is not ready
                        await asyncio.sleep(self.config.redis.block_ms / 1000)
                    continue

                jobs, rejected = await loop.run_in_executor(None, self.transport.consume, len(slots))
                consecutive_errors = 0

                for entry in rejected:
                    self._reject(entry)

                for job, slot in zip(jobs, slots):
                    self._free_slots.remove(slot)
                    task = asyncio.create_task(self._handle_job(job, slot))
                    self._active_tasks.add(task)
                    task.add_done_callback(self._active_tasks.discard)

            except Exception as e:
                consecutive_errors += 1
                logger.error("Consume loop error (%d/%d): %s",
                             consecutive_errors, self.config.max_consecutive_errors, e)
                if consecutive_errors >= self.config.max_consecutive_errors:
                    logger.critical("Too many consecutive errors (%d), shutting down", consecutive_errors)
                    break
                await asyncio.sleep(min(2 ** consecutive_errors, 32))   # 2,4,8,16,32s

    async def _handle_job(self, job: ExecutionRequest, slot: str) -> None:
        """
        Run one job on the slot's executor, holding the slot until this task
        ends. A keep-alive task touches the entry for the job's whole lifetime
        so a long job isn't duplicated.
        """
        job_id = job.job_id
        self._job_tasks[slot] = asyncio.current_task()
        keepalive = asyncio.create_task(self._keepalive_loop(job))
        loop = asyncio.get_running_loop()
        executor_failed = False
        started = time.monotonic()
        try:
            try:
                response = await run_job(slot, job)
            except asyncio.CancelledError:      # only _check_slots_and_beat cancels it: the slot is wedged
                executor_failed = True
                logger.error("[%s] Failed: executor at %s stopped answering ready", job_id, slot)
                return                          # unacked, for redelivery
            except Exception:
                executor_failed = True
                raise
            finally:            # answered or not, nothing is left to give up
                del self._job_tasks[slot]
                self._missed.pop(slot, None)
            JOB_SECONDS.labels(job.language, job.task).observe(time.monotonic() - started)
            if response.get("compile_ms") is not None:
                COMPILE_SECONDS.labels(job.language).observe(response["compile_ms"] / 1000)
            await loop.run_in_executor(None, self._publish, job, response)
            # Ack only after a successful publish (skip-on-failure => redelivery).
            await loop.run_in_executor(None, self.transport.ack, job.stream_id, job_id)
        except Exception as e:
            logger.error("[%s] Failed: %s", job_id, e)   # executor/publish/ack — leave unacked
        finally:
            keepalive.cancel()
            if executor_failed:
                if slot in self._ready_slots:
                    logger.warning("[%s] Executor at %s failed; no work until it reports ready", job_id, slot)
                self._ready_slots.discard(slot)
                self._failed_slots.add(slot)    # an answer already in flight doesn't re-admit it
            self._free_slots.append(slot)

    def _publish(self, job: ExecutionRequest, response: dict) -> None:
        """COMPLETED with the executor's report; FAILED with its error for a worker failure."""
        status = response.get("status")
        if status == "COMPLETED":
            verdict = str(response["report"].get("status_code"))
            logger.info("[%s] Pushing COMPLETED (status_code=%s)", job.job_id, verdict)
            self.transport.publish(job.job_id, "COMPLETED", json.dumps(response["report"], indent=2))
        elif status == "FAILED":
            verdict = ""                    # a worker failure has none
            logger.info("[%s] Pushing FAILED (%s)", job.job_id, response.get("error"))
            self.transport.publish(job.job_id, "FAILED", error=response.get("error"))
        else:
            raise ValueError(f"executor answered with status {status!r}")
        JOBS.labels(job.language, job.task, status, verdict).inc()

    def _reject(self, entry: RejectedEntry) -> None:
        """Publish FAILED for an entry that won't be run, then ack it (unacked if the publish fails)."""
        if entry.job_id:
            try:
                self.transport.publish(entry.job_id, "FAILED", error=entry.error)
                logger.info("[%s] Pushed FAILED (%s)", entry.job_id, entry.error)
                JOBS.labels(entry.language, entry.task, "FAILED", "").inc()
            except Exception as e:
                logger.error("[%s] Failed to push FAILED (%s): %s", entry.job_id, entry.error, e)
                return
        else:
            logger.warning("Entry with no job_id — cannot report (%s)", entry.error)
        self.transport.ack(entry.stream_id, entry.job_id or "")

    async def _check_slots_and_beat(self) -> None:
        """
        At most once per heartbeat_interval: ask every slot's executor whether
        it is ready, then refresh the shared liveness key if any is. With none
        ready the key is left to expire, never deleted. A failed beat is retried
        on the next loop cycle. A draining consumer still checks, but never beats.
        """
        if time.monotonic() - self._last_check < self.config.redis.heartbeat_interval:
            return
        self._last_check = time.monotonic()
        self._clocks.revive()
        self._failed_slots.clear()
        slots = self.config.executor_sockets
        reports = await asyncio.gather(*(readiness(s) for s in slots))
        for s, report in zip(slots, reports):
            self._export_checks(s, report["checks"] if report else {})
            if s not in self._job_tasks or report is not None:
                self._missed.pop(s, None)
                continue
            self._missed[s] = self._missed.get(s, 0) + 1
            if self._missed[s] >= self.config.missed_ready_checks:
                logger.error("Executor at %s missed %d ready checks in a row during a job; giving it up",
                             s, self._missed[s])
                self._job_tasks[s].cancel()     # closes the connection; the slot fails (_handle_job)
        ready = {s for s, report in zip(slots, reports) if report and report["ready"]} - self._failed_slots
        for s in ready - self._ready_slots:
            logger.info("Executor at %s is ready", s)
        for s in self._ready_slots - ready:
            logger.warning("Executor at %s is not ready; it gets no work", s)
        self._ready_slots = ready
        for s in slots:
            SLOT_READY.labels(slot=s).set(s in ready)
        try:
            length, pending = await asyncio.get_running_loop().run_in_executor(None, self.transport.backlog)
            STREAM_LENGTH.set(length)
            STREAM_PENDING.set(pending)
        except Exception as e:
            logger.warning("Reading the stream's backlog failed: %s", e)
        if not ready or not self._running:     # a draining consumer takes no work
            return
        try:
            await asyncio.get_running_loop().run_in_executor(None, self.transport.beat)
        except Exception as e:
            logger.warning("Liveness heartbeat failed: %s", e)
            self._last_check = float("-inf")

    def _export_checks(self, slot: str, checks: dict) -> None:
        """Each check of the slot's latest self-test on the metrics endpoint, and none it no longer reports."""
        for name in self._exported_checks.get(slot, set()) - checks.keys():
            SELF_TEST_CHECK.remove(slot, name)
        for name, status in checks.items():
            SELF_TEST_CHECK.labels(slot=slot, check=name).set(status)
        self._exported_checks[slot] = set(checks)

    async def _keepalive_loop(self, job: ExecutionRequest) -> None:
        """Touch the in-flight entry periodically (a third of the autoclaim threshold)."""
        interval = max(self.config.redis.autoclaim_min_idle_ms / 3000.0, 2.0)
        try:
            while True:
                await asyncio.sleep(interval)
                await asyncio.get_running_loop().run_in_executor(
                    None, self.transport.touch, job.stream_id, job.job_id)
        except asyncio.CancelledError:
            pass

    def _handle_shutdown(self) -> None:
        logger.info("Shutdown signal received, stopping after current tasks...")
        self._running = False

    async def _drain(self) -> None:
        if self._active_tasks:
            logger.info("Waiting for %d active task(s) to finish...", len(self._active_tasks))
            while self._active_tasks:       # still checking, so a wedged slot's job is given up
                await asyncio.wait(self._active_tasks, timeout=self.config.redis.block_ms / 1000)
                await self._check_slots_and_beat()
            logger.info("All tasks finished")
