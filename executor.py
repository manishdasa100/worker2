"""
Executor: judges jobs inside a runsc container, one at a time, for whoever
connects to its unix socket (ADR-0001). Holds no secrets and has no network.

Protocol: one newline-terminated JSON request and one JSON response line per
connection, except the clock connection.

    {"method": "run_job", "job": {<ExecutionRequest fields>}}
      -> {"status": "COMPLETED", "report": {<ExecutionReport fields but internal_error>},
          "compile_ms": <the compile phase's wall time>}     for the consumer's metrics
      -> {"status": "FAILED", "error": "<why>"}     worker failure: bad message,
                                                       unsupported language, jail fault
      -> {"status": "NOT_READY", "error": "<why>"}  refused, nothing ran: the latest
                                                       self-test failed or hasn't finished
    {"method": "ready"}
      -> {"ready": bool, "ran_at": <ISO time or null>, "overhead": {...},
          "timing": {"fastest_ms", "median_ms", "slowest_ms", "baseline_ms", "ran_at"},
          "checks": [{"name", "ok", "detail", "not_applicable"?}]}   (selftest.py)
    {"method": "clock"}       opened and kept by the consumer (host_clock.py): the
                              executor sends an empty line for each reading of the
                              host clock, answered {"cpu_ns": <count>}

`ready` and run_job read the host clock first: without a working clock
connection the executor is not ready (the `host_clock` check). The run phase
judges time on it (sandbox.py). A job that loses it mid-run is a worker failure.

The full self-test (containment, smoke and timing) runs at startup, and again
every SELF_TEST_INTERVAL_S until it passes. After that only its timing checks
run every SELF_TEST_INTERVAL_S, and `ready` combines the startup results with
the latest timing results: `ran_at` stays the full run's, `timing.ran_at` is
the latest timing run's. Each run holds the same lock as jobs, so it never runs
beside one, and waits for the host clock first, without the lock. A run that
loses the clock goes again once the clock is back, not an interval later.

The progress timer (ticket 28) bounds the lock: while it is held, the executor
exits, after logging every thread's stack, unless each jail starts within
BETWEEN_JAILS_TIMEOUT_S of the last and ends within its own bound (sandbox.py).
faulthandler's timer is a thread of its own, so it acts while the event loop is
blocked too. The restart policy starts the executor again, and the consumer
delivers its job again, as after a crash.

    python3 executor.py      # config from the environment (see Dockerfile)
"""
import asyncio
import contextlib
import dataclasses
import faulthandler
import json
import logging
import os
import sys
from typing import Optional

import cgroups
from config import load_config
from judge import Judge
from models import WORKER_FAILURE_CODES, ExecutionRequest
from sandbox import workspace
from selftest import not_ready, self_test, timing_self_test

logger = logging.getLogger("executor")

# Bounds one read: a job at the payload caps (config.py: 48 MiB of test data,
# 2 x 256 KiB of code), JSON-escaped at up to 2x. Bigger fails as too large.
MAX_REQUEST_BYTES = 128 * 1024 * 1024
SELF_TEST_INTERVAL_S = int(os.environ.get("SELF_TEST_INTERVAL_S", 600))
# The consumer answers from a few files in /proc and /sys, in about a millisecond.
CLOCK_TIMEOUT_S = 1
CLOCK_RETRY_S = 0.2


class HostClock:
    """The latest clock connection from the consumer, read on demand."""

    def __init__(self):
        self._connection = None     # (reader, writer)
        self._lock = asyncio.Lock()
        self.drops = 0              # connections lost or replaced

    def attach(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        self._drop()
        self._connection = (reader, writer)

    def holds(self, writer: asyncio.StreamWriter) -> bool:
        return self._connection is not None and self._connection[1] is writer

    async def read_ns(self) -> int:
        """
        The slot's host clock in ns. Raises ConnectionError without a clock connection
        or an answer. A cancelled reading still finishes, so the connection stays in
        step: the sandbox cancels its watchdog in the middle of one.
        """
        return await asyncio.shield(self._read_ns())

    async def _read_ns(self) -> int:
        async with self._lock:
            if self._connection is None:
                raise ConnectionError("no clock connection")
            connection = reader, writer = self._connection
            answered = False
            try:
                writer.write(b"\n")
                await writer.drain()
                cpu_ns = json.loads(await asyncio.wait_for(reader.readline(), CLOCK_TIMEOUT_S))["cpu_ns"]
                if type(cpu_ns) is not int:
                    raise ValueError(f"cpu_ns {cpu_ns!r}")
                answered = True
                return cpu_ns
            except Exception as e:
                raise ConnectionError(f"host clock reading failed: {type(e).__name__}: {e}") from e
            finally:
                if not answered and self._connection is connection:
                    self._drop()        # a late answer would be read as the next reading

    async def wait(self) -> None:
        """Until a reading succeeds."""
        while True:
            try:
                await self.read_ns()
                return
            except ConnectionError:
                await asyncio.sleep(CLOCK_RETRY_S)

    def _drop(self) -> None:
        if self._connection is not None:
            self._connection[1].close()
            self._connection = None
            self.drops += 1


class Executor:
    def __init__(self, judge: Judge):
        self.judge = judge
        self.clock = judge.sandbox.clock = HostClock()
        judge.sandbox.between_jails_s = judge.config.execution.between_jails_timeout_s
        self._one_job = asyncio.Lock()
        self.report = not_ready("the first self-test has not finished")

    async def self_test_forever(self) -> None:
        startup = None      # the full self-test's report, once one passes
        while True:
            # The self-test judges time on the host clock, and the consumer may connect
            # after this socket appears. Without the clock no job runs, so none waits.
            await self.clock.wait()
            drops = self.clock.drops
            async with self._holding_lock():
                if startup is None:
                    self.report = await self_test(self.judge)
                    startup = self.report if self.report["ready"] else None
                else:
                    self.report = await timing_self_test(self.judge, startup)
            # A run that lost the clock says nothing about the worker: it goes again
            # once the clock is back, not an interval later.
            if self.clock.drops == drops:
                await asyncio.sleep(SELF_TEST_INTERVAL_S)

    async def handle(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        try:
            try:
                line = await reader.readline()
            except ValueError as e:    # longer than MAX_REQUEST_BYTES
                response = failed(f"request too large: {e}")
            else:
                response = await self.respond(line, reader, writer)
            if response is not None:
                writer.write(json.dumps(response).encode() + b"\n")
                await writer.drain()
        except Exception:
            logger.exception("Connection failed")
        finally:
            if not self.clock.holds(writer):
                writer.close()

    async def respond(self, line: bytes, reader: asyncio.StreamReader,
                      writer: asyncio.StreamWriter) -> Optional[dict]:
        """The response to one request; None for a clock connection, which is kept."""
        try:
            message = json.loads(line)
            method = message.get("method") if isinstance(message, dict) else None
            if method == "clock":
                self.clock.attach(reader, writer)
                return None
            if method == "ready":
                return await self.readiness()
            if method != "run_job":
                raise ValueError("expected method run_job, ready or clock")
            request = ExecutionRequest(**message["job"])
        except (ValueError, TypeError, KeyError) as e:
            logger.warning("Malformed request: %s", e)
            return failed(f"malformed run_job message: {e}")

        async with self._holding_lock():
            readiness = await self.readiness()
            if not readiness["ready"]:
                failing = ", ".join(c["name"] for c in readiness["checks"] if not c["ok"])
                return {"status": "NOT_READY", "error": f"executor not ready: {failing}"}
            drops = self.clock.drops
            try:
                report = await self.judge.judge(request)
            except Exception as e:      # e.g. a field of the wrong type
                logger.exception("[%s] Judge failed", request.job_id)
                return failed(f"judge failed: {e}")
            try:
                await self.clock.read_ns()
                if self.clock.drops != drops:
                    raise ConnectionError("the clock connection dropped")
            except ConnectionError as e:
                logger.error("[%s] Lost the host clock mid-run: %s", request.job_id, e)
                return failed(f"lost the host clock mid-run: {e}")
        if report.status_code in WORKER_FAILURE_CODES:
            return failed(report.internal_error or report.status_msg)
        fields = dataclasses.asdict(report)
        compile_ms = fields.pop("compile_ms")     # the backend's report stays as it was
        del fields["internal_error"]              # always None here: an internal error is FAILED above
        return {"status": "COMPLETED", "report": fields, "compile_ms": compile_ms}

    @contextlib.asynccontextmanager
    async def _holding_lock(self):
        """The job lock, with the progress timer running while it is held."""
        async with self._one_job:
            faulthandler.dump_traceback_later(self.judge.sandbox.between_jails_s, exit=True)
            try:
                yield
            finally:
                faulthandler.cancel_dump_traceback_later()

    async def readiness(self) -> dict:
        """The latest self-test, with the host clock checked now: it can drop between self-tests."""
        try:
            clock = {"name": "host_clock", "ok": True,
                     "detail": f"{await self.clock.read_ns() // 1_000_000} ms of CPU on the host"}
        except ConnectionError as e:
            clock = {"name": "host_clock", "ok": False, "detail": str(e)}
        return {**self.report, "ready": self.report["ready"] and clock["ok"],
                "checks": [*self.report["checks"], clock]}


def failed(error: str) -> dict:
    return {"status": "FAILED", "error": error}


async def serve(path: str) -> None:
    config = load_config(env_file=None)
    executor = Executor(Judge(config))
    if os.path.exists(path):
        os.unlink(path)          # left by a crashed predecessor
    server = await asyncio.start_unix_server(executor.handle, path, limit=MAX_REQUEST_BYTES)
    os.chmod(path, 0o666)        # the host consumer isn't root; the mounted dir gates access
    logger.info("Executor serving on %s", path)
    async with server:
        await asyncio.gather(server.serve_forever(), executor.self_test_forever())


def main() -> None:
    logging.basicConfig(level=os.environ.get("LOG_LEVEL", "INFO").upper(), stream=sys.stdout,
                        format="[%(asctime)s] %(levelname)-7s %(name)-10s %(message)s")
    try:
        cgroups.require()
        with workspace():   # refuse to start if job workspaces can't be mounted
            pass
    except RuntimeError as e:
        logger.error("Refusing to start: %s", e)
        sys.exit(1)
    asyncio.run(serve(os.environ.get("EXECUTOR_SOCKET", "/run/executor/executor.sock")))


if __name__ == "__main__":
    main()
