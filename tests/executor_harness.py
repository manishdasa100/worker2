"""
Seam A: a real executor container under runsc, reached only through its socket.

    with ExecutorContainer() as executor:
        executor.run_job(job_id=..., language=..., ...)   # -> response dict
        executor.ready()                                  # -> the latest self-test report

It serves the executor the host clock with the consumer's own code
(host_clock.serve), from a thread here; the consumer runs it in a process per slot
(ticket 31), which matters only while it parses a large response, and this harness
parses none during a job. stop_clock() takes it away, and `with
executor.slow_clock(s):` answers each reading late. `with executor.hog():`
keeps the executor's core busy from another container.

Entering waits for the startup self-test and fails unless it passed; pass
require_ready=False to inspect a failing one. restart=True runs the container
under production's restart policy instead of removing it when it stops, and
wait_until_ready() waits out a restart. docker_args go to `docker run`;
cpu is the CPU it is pinned to, slot 1's by default. SLOT_CPUS lists the slots'
CPUs, slot 1's first (default 1,2). On the VM, set it to the hardware threads
the slots run on (runbook section 5).

Builds the image from this checkout first (cached, so quick when unchanged), unless
EXECUTOR_IMAGE names one to run as it is: on the VM, the image pulled from OCIR, since
the VM never builds one (README "Deploying"). Each executor container runs under
production's memory ceiling.
EXECUTOR_RUNTIME picks the Docker runtime: it must be runsc with
--host-uds=create, or the socket never appears on the host (ticket 04).
"""
import contextlib
import json
import os
import re
import shutil
import socket
import subprocess
import sys
import tempfile
import threading
import time

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
import host_clock  # noqa: E402  the consumer's code

IMAGE = os.environ.get("EXECUTOR_IMAGE", "codinglemons-executor")
RUNTIME = os.environ.get("EXECUTOR_RUNTIME", "runsc-executor")
# Production's memory ceiling, read from the script that deploys it: every job here must fit under it.
with open(os.path.join(ROOT, "deploy", "run-executor.sh")) as script:
    MEMORY = re.search(r"--memory=(\S+)", script.read()).group(1)
SLOT_CPUS = [int(cpu) for cpu in os.environ.get("SLOT_CPUS", "1,2").split(",")]
STARTUP_TIMEOUT_S = 60
SELF_TEST_TIMEOUT_S = 600
JOB_TIMEOUT_S = 300


class ExecutorContainer:
    def __init__(self, docker_args=(), require_ready=True, cpu=None, restart=False):
        self.docker_args = list(docker_args)
        self.restart = restart
        # Slot 1's CPU, as in production; unpinned, JIT threads run in parallel
        # and CPU time outgrows wall time. A one-CPU box has only CPU 0.
        if cpu is None:
            cpu = SLOT_CPUS[0] if os.cpu_count() > 1 else 0
        self.cpu = cpu
        self.require_ready = require_ready
        self.dir = tempfile.mkdtemp(prefix="executor-")   # short: AF_UNIX paths max out at 108 bytes
        os.chmod(self.dir, 0o777)                         # the container's root binds the socket here
        self.socket = os.path.join(self.dir, "executor.sock")
        self.container = None
        self.clock = None       # (stop, thread) while the clock is served

    def __enter__(self):
        # Host network for the build only, so apt works on hosts whose bridge can't resolve.
        if "EXECUTOR_IMAGE" not in os.environ:     # a pulled image runs as it is (README "Deploying")
            subprocess.run(["docker", "build", "-q", "--network=host", "-t", IMAGE, ROOT],
                           check=True, stdout=subprocess.DEVNULL)
        self.container = subprocess.run(
            # SYS_ADMIN (gVisor's, not the host's) lets the executor mount each job's workspace.
            ["docker", "run", "-d", "--restart=unless-stopped" if self.restart else "--rm",
             f"--runtime={RUNTIME}", "--network=none", "--cap-add=SYS_ADMIN",
             f"--cpuset-cpus={self.cpu}", f"--memory={MEMORY}", f"--memory-swap={MEMORY}",
             # Passed on when set here: a dev box too noisy for the 5% default sets it (README).
             "-e", "TIMING_SPREAD_PERCENT",
             "-v", f"{self.dir}:/run/executor", *self.docker_args, IMAGE],
            check=True, capture_output=True, text=True).stdout.strip()
        self.serve_clock()
        deadline = time.monotonic() + STARTUP_TIMEOUT_S
        while not os.access(self.socket, os.W_OK):     # bound, then chmod'ed for us
            if time.monotonic() > deadline or not self._running():
                logs = self.logs()
                self.__exit__()
                raise RuntimeError(f"executor did not open its socket:\n{logs}")
            time.sleep(0.2)
        while (report := self.ready())["ran_at"] is None:
            if time.monotonic() > deadline + SELF_TEST_TIMEOUT_S:
                self.__exit__()
                raise RuntimeError(f"the startup self-test did not finish: {report}")
            time.sleep(1)
        if self.require_ready and not report["ready"]:
            self.__exit__()
            raise RuntimeError("executor not ready: " + json.dumps(
                [c for c in report["checks"] if not c["ok"]], indent=2))
        return self

    def __exit__(self, *exc):
        if self.clock:
            self.clock[0].set()     # its connection ends with the container
            self.clock = None
        if self.container:
            subprocess.run(["docker", "rm", "-f", self.container], capture_output=True)
            self.container = None
        shutil.rmtree(self.dir, ignore_errors=True)

    def serve_clock(self):
        """Serve the host clock as the consumer does, reconnecting after a drop."""
        stop = threading.Event()
        thread = threading.Thread(target=host_clock.serve, args=(self.socket, stop), daemon=True)
        thread.start()
        self.clock = (stop, thread)

    def stop_clock(self) -> socket.socket:
        """
        Stop serving the clock. Returns a clock connection that takes the served one's
        place and never answers; close it to leave the executor none.
        """
        stop, thread = self.clock
        stop.set()
        silent = socket.socket(socket.AF_UNIX)
        silent.connect(self.socket)
        silent.sendall(host_clock.CLOCK_REQUEST)
        thread.join(10)         # the executor closes the connection it replaces
        self.clock = None
        return silent

    @contextlib.contextmanager
    def slow_clock(self, delay_s):
        """While the block runs, the host clock answers each reading delay_s late."""
        self.stop_clock().close()
        s = socket.socket(socket.AF_UNIX)
        s.connect(self.socket)
        cgroup = host_clock.peer_cgroup(s)
        s.sendall(host_clock.CLOCK_REQUEST)

        def answer():
            with s, s.makefile("rb") as f:
                try:
                    while f.readline(2) == b"\n":
                        time.sleep(delay_s)
                        s.sendall(json.dumps({"cpu_ns": host_clock.cpu_ns(cgroup)}).encode() + b"\n")
                except OSError:
                    pass        # replaced: the executor closed it

        thread = threading.Thread(target=answer, daemon=True)
        thread.start()
        try:
            yield
        finally:
            self.serve_clock()
            thread.join(10)
            deadline = time.monotonic() + 30
            while not self.ready()["ready"]:
                if time.monotonic() > deadline:
                    raise RuntimeError("not ready again once the clock was back")
                time.sleep(0.2)

    @contextlib.contextmanager
    def hog(self):
        """A busy loop in a second container (runc), pinned to the executor's core, while the block runs."""
        hog = subprocess.run(
            ["docker", "run", "-d", "--rm", "--network=none", f"--cpuset-cpus={self.cpu}",
             "--entrypoint", "python3", IMAGE, "-c", "while True: pass"],
            check=True, capture_output=True, text=True).stdout.strip()
        try:
            yield
        finally:
            subprocess.run(["docker", "rm", "-f", hog], capture_output=True)

    def send(self, line: bytes) -> dict:
        """One connection: send `line`, read the one-line JSON response."""
        with socket.socket(socket.AF_UNIX) as s:
            s.settimeout(JOB_TIMEOUT_S)
            s.connect(self.socket)
            s.sendall(line)
            s.shutdown(socket.SHUT_WR)
            data = b""
            while chunk := s.recv(65536):
                data += chunk
        if not data:
            raise ConnectionError("the executor closed the connection without answering")
        return json.loads(data)

    def ready(self) -> dict:
        return self.send(b'{"method": "ready"}\n')

    def wait_until_ready(self, timeout=STARTUP_TIMEOUT_S + SELF_TEST_TIMEOUT_S) -> None:
        """Until `ready` passes, through a restart: no socket, or one that closes unanswered."""
        deadline = time.monotonic() + timeout
        while True:
            try:
                if self.ready()["ready"]:
                    return
            except OSError:
                pass
            if time.monotonic() > deadline:
                raise RuntimeError("the executor is not ready")
            time.sleep(1)

    def restarts(self) -> int:
        return int(subprocess.run(["docker", "inspect", "-f", "{{.RestartCount}}", self.container],
                                  check=True, capture_output=True, text=True).stdout)

    def run_job(self, **job) -> dict:
        return self.send(json.dumps({"method": "run_job", "job": job}).encode() + b"\n")

    def logs(self) -> str:
        if not self.container:
            return ""
        return subprocess.run(["docker", "logs", self.container], stdout=subprocess.PIPE,
                              stderr=subprocess.STDOUT, text=True).stdout

    def _running(self) -> bool:
        out = subprocess.run(["docker", "inspect", "-f", "{{.State.Running}}", self.container],
                             capture_output=True, text=True).stdout.strip()
        return out == "true"
