"""
The host clock (ADR-0006): the consumer serves each slot's executor the host
kernel's count of the CPU time used by the slot's sandboxed processes. The
executor can't read it from inside gVisor.

The count is `usage_usec` in the cpu.stat of the slot container's host cgroup
(/sys/fs/cgroup/system.slice/docker-<id>.scope under Docker's systemd driver),
less the on-CPU time of gVisor's own processes in it: the Sentry, the gofer and
fd-parking, which are the processes whose parent is outside the cgroup, summed
over their threads' schedstat. What remains is the systrap stubs', which run
the executor, nsjail and the user code.

The cgroup is found without Docker access: the peer of the executor's
`--host-uds=create` socket is runsc's gofer (SO_PEERCRED), which is in it.

Clock connection, which the consumer opens to the executor's socket and keeps:

    consumer -> {"method": "clock"}
    executor -> an empty line, whenever it wants a reading
    consumer -> {"cpu_ns": <count>}

Anything but a single newline closes it, and the consumer opens a new one. The
consumer never runs anything the executor sends.

The consumer serves each slot from a clock process of its own (Clocks), not a
thread: a thread waits for the GIL, which a long C call keeps. json.loads keeps it
for seconds on the largest response (ticket 31), past the executor's 1 s wait.
"""
import json
import logging
import multiprocessing
import multiprocessing.connection
import os
import signal
import socket
import struct
import threading
from logging.handlers import QueueHandler

logger = logging.getLogger(__name__)

CGROUP_ROOT = "/sys/fs/cgroup"
CLOCK_REQUEST = b'{"method": "clock"}\n'
RETRY_S = 1
GONE = (FileNotFoundError, ProcessLookupError)     # a process or thread that exited since its listing
# A fresh interpreter: none of the consumer's threads, file descriptors or signal handlers.
SPAWN = multiprocessing.get_context("spawn")


class Clocks:
    """
    One clock process per executor socket from start() to stop(), each serving the
    clock as serve() does. revive() starts again any that died: its executor saw a
    dropped connection. Each sends its log records here over a pipe of its own.
    """

    def __init__(self, socket_paths):
        self._paths = list(socket_paths)
        self._processes = {}

    def start(self) -> None:
        for path in self._paths:
            self._spawn(path)

    def revive(self) -> None:
        # ponytail: called at each slot check, so a dead clock process leaves its slot not ready
        # for up to REDIS_HEARTBEAT_INTERVAL; wait on the processes' sentinels if that matters.
        for path in self._paths:
            if not self._processes[path].is_alive():
                logger.warning("The clock process for %s exited (code %s); starting another",
                               path, self._processes[path].exitcode)
                self._spawn(path)

    def stop(self) -> None:
        for process in self._processes.values():
            process.kill()      # it ignores SIGTERM
            process.join()

    def _spawn(self, path: str) -> None:
        # A pipe each, not one queue: a process killed while it sends a record would keep a
        # shared queue's lock, and every other process would wait for it for good.
        logs, its_logs = SPAWN.Pipe(duplex=False)
        process = SPAWN.Process(target=_serve_while_parent_lives, name=f"clock {path}",
                                args=(path, its_logs, logger.getEffectiveLevel()))
        process.start()
        its_logs.close()        # so that its exit ends the pipe
        threading.Thread(target=_log_records, args=(logs,), name=f"clock logs {path}", daemon=True).start()
        self._processes[path] = process


def _log_records(logs) -> None:
    """Log here each record a clock process sends, until it exits."""
    with logs:
        while True:
            try:
                record = logs.recv()
            except (EOFError, OSError):     # it exited, perhaps in the middle of a record
                return
            logging.getLogger(record.name).handle(record)


class _PipeHandler(QueueHandler):
    """Sends each record, made picklable as QueueHandler does, over a multiprocessing pipe."""

    def enqueue(self, record: logging.LogRecord) -> None:
        self.queue.send(record)


def _serve_while_parent_lives(socket_path: str, logs, level: int) -> None:
    """A clock process: serve socket_path until killed or until the process that started it exits."""
    # A SIGINT or SIGTERM for the whole group (Ctrl-C, systemd) is for the consumer, which
    # still needs the clock while it drains. It kills this process when it is done.
    signal.signal(signal.SIGINT, signal.SIG_IGN)
    signal.signal(signal.SIGTERM, signal.SIG_IGN)
    logging.getLogger().addHandler(_PipeHandler(logs))
    logging.getLogger().setLevel(level)
    threading.Thread(target=serve, args=(socket_path, threading.Event()), daemon=True).start()
    multiprocessing.connection.wait([multiprocessing.parent_process().sentinel])


def cpu_ns(cgroup: str, proc: str = "/proc") -> int:
    """The host clock in ns: the cgroup's CPU time, less its processes whose parent is outside it."""
    with open(os.path.join(cgroup, "cpu.stat")) as f:
        usage_ns = 1000 * int(next(line for line in f if line.startswith("usage_usec ")).split()[1])
    with open(os.path.join(cgroup, "cgroup.procs")) as f:
        pids = set(f.read().split())
    # ponytail: threads of gVisor's that exit drop out of this sum and count as stub time
    # (ticket 27: nothing showed it mattering). Re-check if readings jump.
    gvisor_ns = 0
    for pid in pids:
        try:
            with open(f"{proc}/{pid}/stat") as f:
                if f.read().rsplit(")", 1)[1].split()[1] in pids:   # a stub: its parent is in the cgroup
                    continue
            tids = os.listdir(f"{proc}/{pid}/task")
        except GONE:
            continue
        for tid in tids:
            try:
                with open(f"{proc}/{pid}/task/{tid}/schedstat") as f:
                    gvisor_ns += int(f.read().split()[0])
            except GONE:
                pass
    return usage_ns - gvisor_ns


def peer_cgroup(sock: socket.socket) -> str:
    """The host cgroup directory (cgroup v2) of the process at the other end of sock."""
    pid, _, _ = struct.unpack("3i", sock.getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED, 12))
    with open(f"/proc/{pid}/cgroup") as f:
        for line in f:
            if line.startswith("0::"):
                return CGROUP_ROOT + line[3:].strip()
    raise RuntimeError(f"socket peer {pid} is in no cgroup v2")


def serve(socket_path: str, stop: threading.Event) -> None:
    """Serve the host clock to the executor at socket_path until stop is set, reopening after a drop."""
    # ponytail: stop is seen only between connections, not while one is open; callers
    # run this as a daemon thread, and a connection ends with its executor.
    last_problem = None
    while not stop.is_set():
        try:
            with socket.socket(socket.AF_UNIX) as s:
                s.connect(socket_path)
                cgroup = peer_cgroup(s)
                cpu_ns(cgroup)      # refuse a slot whose cgroup can't be read
                s.sendall(CLOCK_REQUEST)
                logger.info("Serving the host clock to %s from %s", socket_path, cgroup)
                last_problem = None
                problem = _answer(s, cgroup)
        except Exception as e:
            problem = f"{type(e).__name__}: {e}"
        if problem != last_problem:     # once per cause, not once per retry
            logger.warning("No clock connection to %s: %s", socket_path, problem)
            last_problem = problem
        stop.wait(RETRY_S)


def _answer(s: socket.socket, cgroup: str) -> str:
    """Answer each empty line with a reading until the connection ends; why it ended."""
    with s.makefile("rb") as f:
        while (line := f.readline(2)) == b"\n":
            s.sendall(json.dumps({"cpu_ns": cpu_ns(cgroup)}).encode() + b"\n")
    return f"the executor sent {line!r}" if line else "the executor closed it"
