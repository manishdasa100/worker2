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
"""
import json
import logging
import os
import socket
import struct
import threading

logger = logging.getLogger(__name__)

CGROUP_ROOT = "/sys/fs/cgroup"
CLOCK_REQUEST = b'{"method": "clock"}\n'
RETRY_S = 1
GONE = (FileNotFoundError, ProcessLookupError)     # a process or thread that exited since its listing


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
