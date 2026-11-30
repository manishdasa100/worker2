"""
The ratios that nsjail's two backstops rest on (ticket 29). Re-run after any gVisor
or base-image upgrade:

    .venv/bin/python tools/measure_backstops.py

  * gVisor's CPU count / the judged time, for 1, 2 and 4 threads that spin in one
    run jail. rlimit_cpu counts on gVisor's count and must not act before the
    watchdog does on the judged time. It sits at least 2x above every enforced
    limit, so the largest ratio here must stay under 2; under 1.8 once ticket 23's
    10% overshoot applies to long runs. Past that the sandbox fails the job closed.
  * The judged time / the wall time, for a program that makes system calls
    nonstop. The Sentry's time is not in the judged time, so such a program reaches
    the wall limit (2 x limit + 1 s) first once this ratio drops below about 0.33.

Runs a C program in the executor's own run jail, inside the executor image under
runsc, pinned to slot 1's CPU (the first of SLOT_CPUS, default 1) and served the host clock from here as the
consumer serves it. An empty run's cost is taken off every reading, as the
self-test does for the executor. Needs Docker.
"""
import asyncio
import os
import shutil
import statistics
import subprocess
import sys
import tempfile
import threading

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
SLOT_CPU = os.environ.get("SLOT_CPUS", "1").split(",")[0]
IMAGE = os.environ.get("EXECUTOR_IMAGE", "codinglemons-executor")
RUNTIME = os.environ.get("EXECUTOR_RUNTIME", "runsc-executor")
SOCKET = "clock.sock"
RUNS, SPIN_S = 5, 3

# stdin "spin N S": N threads spin for S s of wall time; "syscalls 0 S": getppid nonstop.
PROGRAM = r"""
#include <pthread.h>
#include <stdio.h>
#include <string.h>
#include <sys/syscall.h>
#include <time.h>
#include <unistd.h>

static double seconds;
static double now(void) { struct timespec t; clock_gettime(CLOCK_MONOTONIC, &t); return t.tv_sec + t.tv_nsec / 1e9; }
static void *spin(void *arg) { double end = now() + seconds; while (now() < end) {} return arg; }

int main(void) {
    char mode[16]; int n;
    if (scanf("%15s %d %lf", mode, &n, &seconds) != 3) return 2;
    if (!strcmp(mode, "syscalls")) {
        double end = now() + seconds;
        while (now() < end) for (int i = 0; i < 1000; i++) syscall(SYS_getppid);
        return 0;
    }
    pthread_t t[64];
    for (int i = 0; i < n; i++) pthread_create(&t[i], NULL, spin, NULL);
    for (int i = 0; i < n; i++) pthread_join(t[i], NULL);
    return 0;
}
"""


def on_host() -> None:
    sys.path.insert(0, ROOT)
    import host_clock
    subprocess.run(["docker", "build", "-q", "--network=host", "-t", IMAGE, ROOT],
                   check=True, stdout=subprocess.DEVNULL)
    run_dir = tempfile.mkdtemp(prefix="backstops-")   # short: AF_UNIX paths max out at 108 bytes
    os.chmod(run_dir, 0o777)                          # the container's root binds the socket here
    stop = threading.Event()
    threading.Thread(target=host_clock.serve, args=(os.path.join(run_dir, SOCKET), stop), daemon=True).start()
    try:
        subprocess.run(["docker", "run", "--rm", f"--runtime={RUNTIME}", "--network=none", "--cap-add=SYS_ADMIN",
                        f"--cpuset-cpus={SLOT_CPU}", "-v", f"{HERE}:/tools:ro", "-v", f"{run_dir}:/run/executor", IMAGE,
                        "python3", "-u", "/tools/measure_backstops.py", "--in-container"], check=True)
    finally:
        stop.set()
        shutil.rmtree(run_dir, ignore_errors=True)


async def in_container() -> None:
    sys.path.insert(0, "/opt/executor")
    from config import load_config
    from executor import HostClock
    from judge import Judge
    from languages import get_language
    from sandbox import workspace

    clock = HostClock()

    async def attach(reader, writer):
        await reader.readline()     # the consumer's {"method": "clock"}
        clock.attach(reader, writer)

    path = os.path.join("/run/executor", SOCKET)
    await asyncio.start_unix_server(attach, path)
    os.chmod(path, 0o666)
    await clock.wait()

    judge = Judge(load_config(env_file=None))
    sandbox = judge.sandbox
    sandbox.clock = clock
    lang = get_language("c")
    with workspace() as code_dir:
        lang.write_files(code_dir, "", PROGRAM)
        outcome = await judge._compile(lang, code_dir)
        assert outcome.ok, outcome.error_message

        async def runs(stdin):
            results = []
            for _ in range(RUNS):
                r = await sandbox.run(command=lang.run_command(64), code_dir=code_dir, toolchain=lang.run_toolchain,
                                      stdin_data=stdin, time_limit_ms=20_000, memory_limit=64)
                assert r.exit_code == 0 and not r.time_limit_hit, r
                results.append(r)
            return results

        empty = await runs("spin 0 0\n")
        sandbox.overhead_cpu_ms = int(statistics.median(r.cpu_ms for r in empty))
        sandbox.overhead_time_ms = int(statistics.median(r.time_ms for r in empty))
        print(f"empty run (taken off below): gVisor {sandbox.overhead_cpu_ms} ms, judged {sandbox.overhead_time_ms} ms")
        print(f"{RUNS} runs of {SPIN_S} s each; per run: gVisor/judged/wall ms")
        print(f"{'program':<12} {'gVisor/judged max':>17} {'judged/wall min':>15}  runs")
        for name, stdin in [("1 thread", f"spin 1 {SPIN_S}"), ("2 threads", f"spin 2 {SPIN_S}"),
                            ("4 threads", f"spin 4 {SPIN_S}"), ("syscalls", f"syscalls 0 {SPIN_S}")]:
            results = await runs(stdin + "\n")
            print(f"{name:<12} {max(r.cpu_ms / r.time_ms for r in results):>17.2f} "
                  f"{min(r.time_ms / r.wall_ms for r in results):>15.2f}  "
                  + " ".join(f"{r.cpu_ms}/{r.time_ms}/{r.wall_ms}" for r in results))


if __name__ == "__main__":
    if "--in-container" in sys.argv:
        asyncio.run(in_container())
    else:
        on_host()
