"""
A stand-in executor for Seam B: answers run_job and ready on its unix socket the way
the test says, with no jails, so consumer behaviour is tested fast and deterministically.

    async with StubExecutor(path) as stub:
        stub.reply = lambda job: {"status": "FAILED", "error": "boom"}   # sync or async
        stub.reply = crash          # dies mid-job: the connection closes unanswered
        stub.reply = wedge          # wedges mid-job: answers nothing, ready included, until `answering`
        stub.ready = False          # what `ready` reports
        stub.checks = [{"name": "timing_spread", "ok": False}]   # and its checks
        ...
        stub.jobs     # every job received, in order
        stub.abandoned  # ids of the jobs whose connection the consumer closed while wedged
        await stub.read_clock()   # a reading over the consumer's latest clock connection
        await stub.send_clock(b"x\n")   # anything else: the consumer's raw answer line
        stub.drop_clock()         # closes that connection
        stub.clock_pid()          # the pid of the process at the consumer's end of it
"""
import asyncio
import inspect
import json
import os
import socket
import struct


def accepted(job: dict) -> dict:
    """The default reply: an Accepted report for the job, compiled in 250 ms."""
    return {"status": "COMPLETED", "compile_ms": 250, "report": {
        "execution_id": job["job_id"], "language": job["language"], "task": job["task"],
        "status_code": "ACC", "status_msg": "Accepted",
        "total_testcases": len(job["test_cases"]), "total_correct": len(job["test_cases"])}}


class Crash(Exception):
    pass


def crash(job: dict) -> dict:
    """A reply that kills the executor mid-job: the connection closes with no answer."""
    raise Crash


class Wedge(Exception):
    pass


def wedge(job: dict) -> dict:
    """
    A reply that wedges the executor mid-job, as a frozen container would: it answers
    neither this job nor any `ready` until the test sets `answering` again.
    """
    raise Wedge


class StubExecutor:
    def __init__(self, path: str, ready: bool = True):
        self.path = path
        self.jobs = []
        self.reply = accepted
        self.ready = ready
        self.checks: list = []
        self.answering = True   # False once wedged
        self.abandoned = []
        self.clocks = []        # every clock connection the consumer opened: (reader, writer)
        self._server = None

    async def __aenter__(self):
        self._server = await asyncio.start_unix_server(self._handle, self.path)
        return self

    async def __aexit__(self, *exc):
        for _, writer in self.clocks:
            writer.close()
        self._server.close()
        await self._server.wait_closed()
        os.unlink(self.path)

    async def read_clock(self) -> int:
        return json.loads(await self.send_clock(b"\n"))["cpu_ns"]

    async def send_clock(self, line: bytes) -> bytes:
        """Send line over the latest clock connection; the consumer's answer line (b"" if it closed)."""
        reader, writer = self.clocks[-1]
        writer.write(line)
        return await reader.readline()

    def drop_clock(self) -> None:
        self.clocks[-1][1].close()

    def clock_pid(self) -> int:
        sock = self.clocks[-1][1].get_extra_info("socket")
        return struct.unpack("3i", sock.getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED, 12))[0]

    async def _handle(self, reader, writer):
        try:
            message = json.loads(await reader.readline())
            if message["method"] == "clock":
                self.clocks.append((reader, writer))
                return
            if message["method"] == "ready":
                if not self.answering:
                    await reader.read()     # until the consumer gives up
                    return
                response = {"ready": self.ready, "ran_at": "2026-01-01T00:00:00+00:00", "checks": self.checks}
            else:
                assert message["method"] == "run_job", message
                self.jobs.append(message["job"])
                response = self.reply(message["job"])
                if inspect.isawaitable(response):
                    response = await response
            writer.write(json.dumps(response).encode() + b"\n")
            await writer.drain()
        except Crash:
            pass
        except Wedge:
            self.answering = False
            await reader.read()             # until the consumer closes the job's connection
            self.abandoned.append(message["job"]["job_id"])
        finally:
            if all(writer is not w for _, w in self.clocks):
                writer.close()
