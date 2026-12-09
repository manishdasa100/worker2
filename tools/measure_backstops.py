"""
The ratios that nsjail's two backstops rest on (ticket 29). Re-run after any gVisor
or base-image upgrade:

    .venv/bin/python tools/measure_backstops.py

  * gVisor's CPU count / the judged time, for 1, 2 and 4 threads that spin in one
    run jail. rlimit_cpu counts on gVisor's count and must not act before the
    watchdog does on the judged time. rlimit_cpu sits at least 2x above every
    enforced limit, so the largest ratio here must stay under 2; under 1.8 once
    ticket 23's 10% overshoot applies to long runs. Past that the sandbox fails the
    job closed. The count is the program's own (getrusage), the one rlimit_cpu
    limits, so nothing is taken off it.
  * The judged time / the wall time, for a program that makes system calls
    nonstop. The Sentry's time is not in the judged time, so such a program reaches
    the wall limit (2 x limit + 1 s) first once this ratio drops below about 0.33.

Runs a C program in the executor's own run jail, inside the executor image under
runsc, pinned to slot 1's CPU (the first of SLOT_CPUS, default 1) and served the host clock from a
thread here, with the consumer's code (host_clock.serve). An empty run's judged time is taken off every judged time, as
the self-test does for the executor. Needs Docker. tools/measure_compiles.py runs the
same way, with on_host() and judge_with_clock() from here.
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
#include <sys/resource.h>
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
    } else {
        pthread_t t[64];
        for (int i = 0; i < n; i++) pthread_create(&t[i], NULL, spin, NULL);
        for (int i = 0; i < n; i++) pthread_join(t[i], NULL);
    }
    struct rusage u;   /* gVisor's count for this process, all threads: what rlimit_cpu limits */
    getrusage(RUSAGE_SELF, &u);
    printf("%ld\n", (u.ru_utime.tv_sec + u.ru_stime.tv_sec) * 1000L + (u.ru_utime.tv_usec + u.ru_stime.tv_usec) / 1000);
    return 0;
}
"""


def on_host(script=__file__, files=None) -> None:
    """
    Build the image, serve the host clock, and run tools/`script` --in-container in it.
    `files` ({name: text}) are written where the container sees them, /run/executor.
    """
    sys.path.insert(0, ROOT)
    import host_clock
    if "EXECUTOR_IMAGE" not in os.environ:     # a pulled image runs as it is (README "Deploying")
        subprocess.run(["docker", "build", "-q", "--network=host", "-t", IMAGE, ROOT],
                       check=True, stdout=subprocess.DEVNULL)
    run_dir = tempfile.mkdtemp(prefix="measure-")     # short: AF_UNIX paths max out at 108 bytes
    os.chmod(run_dir, 0o777)                          # the container's root binds the socket here
    for name, text in (files or {}).items():
        with open(os.path.join(run_dir, name), "w") as f:
            f.write(text)
    stop = threading.Event()
    threading.Thread(target=host_clock.serve, args=(os.path.join(run_dir, SOCKET), stop), daemon=True).start()
    try:
        subprocess.run(["docker", "run", "--rm", f"--runtime={RUNTIME}", "--network=none", "--cap-add=SYS_ADMIN",
                        f"--cpuset-cpus={SLOT_CPU}", "-v", f"{HERE}:/tools:ro", "-v", f"{run_dir}:/run/executor", IMAGE,
                        "python3", "-u", f"/tools/{os.path.basename(script)}", "--in-container"], check=True)
    finally:
        stop.set()
        shutil.rmtree(run_dir, ignore_errors=True)


async def judge_with_clock():
    """In the container: a Judge whose sandbox reads the host clock that on_host serves."""
    sys.path.insert(0, "/opt/executor")
    from config import load_config
    from executor import HostClock
    from judge import Judge

    clock = HostClock()

    async def attach(reader, writer):
        await reader.readline()     # the consumer's {"method": "clock"}
        clock.attach(reader, writer)

    path = os.path.join("/run/executor", SOCKET)
    await asyncio.start_unix_server(attach, path)
    os.chmod(path, 0o666)
    await clock.wait()
    judge = Judge(load_config(env_file=None))
    judge.sandbox.clock = clock
    return judge


async def in_container() -> None:
    judge = await judge_with_clock()
    from languages import get_language
    from sandbox import workspace

    sandbox = judge.sandbox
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

        def gvisor_ms(r):
            return int(r.stdout.split()[-1])

        empty = await runs("spin 0 0\n")
        sandbox.overhead_time_ms = int(statistics.median(r.time_ms for r in empty))
        print(f"empty run: judged {sandbox.overhead_time_ms} ms (taken off below), "
              f"gVisor {statistics.median(gvisor_ms(r) for r in empty)} ms (not taken off)")
        print(f"{RUNS} runs of {SPIN_S} s each; per run: gVisor/judged/wall ms")
        print(f"{'program':<12} {'gVisor/judged max':>17} {'judged/wall min':>15}  runs")
        for name, stdin in [("1 thread", f"spin 1 {SPIN_S}"), ("2 threads", f"spin 2 {SPIN_S}"),
                            ("4 threads", f"spin 4 {SPIN_S}"), ("syscalls", f"syscalls 0 {SPIN_S}")]:
            results = await runs(stdin + "\n")
            print(f"{name:<12} {max(gvisor_ms(r) / r.time_ms for r in results):>17.2f} "
                  f"{min(r.time_ms / r.wall_ms for r in results):>15.2f}  "
                  + " ".join(f"{gvisor_ms(r)}/{r.time_ms}/{r.wall_ms}" for r in results))


if __name__ == "__main__":
    if "--in-container" in sys.argv:
        asyncio.run(in_container())
    else:
        on_host()
