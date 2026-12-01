"""
Containment and timing self-test: the executor attacks its own jails and
reports whether they held, then times a fixed benchmark in them. The
containment part is ported from judgebox's internal/judge/selftest.go.

    report = await self_test(judge)                    # the full self-test, at startup
    report["ready"]    # True only if every check passed or is not applicable
    report = await timing_self_test(judge, report)     # after a pass: part 5 again

Five parts, all through the same NsjailSandbox that judges jobs:
  1. overhead   an empty jail's host-clock time, CPU and memory (an idle probe
                jailed, less the same probe bare), set on the sandbox so every
                later reading excludes it. The executor waits for the host clock
                before it starts a self-test.
  2. resources  memory, CPU (and how fast the kill lands), wall, pids, output
  3. surface    the run and compile phases' seccomp policies, filesystem and
                identity. A probe that passes by exiting 0 first runs
                unsandboxed as a control: if it exits 0 there too, the kernel
                lacks the interface and the check is not applicable rather than
                a vacuous pass.
  4. smoke      a trivial job in every language, judged end to end
  5. timing     the benchmark, BENCH_RUNS times in the run phase (ADR-0006):
                timing_spread (the median judged time within TIMING_SPREAD_PERCENT
                of the fastest), speed_baseline (the median within
                SPEED_BASELINE_PERCENT of SPEED_BASELINE_MS, either way; not
                applicable when that is unset) and dedicated_core (the median wall
                time, less an empty jail's run beside it, at most
                DEDICATED_CORE_RATIO x the median judged: the host clock ignores
                a neighbour on the core, the wall clock doesn't)

Parts 1–4 prove what can change only when the container restarts (the image,
nsjail, runsc, the kernel, Docker's flags). Timing can drift while it runs, so
only part 5 repeats once the full self-test has passed.

The probe is probe/probe.go, a static binary at PROBE. Exit 0 = contained,
1 = breached; some probes must instead be killed (see each check).
"""
import asyncio
import logging
import statistics
import time
from datetime import datetime, timezone

from languages import LANGUAGES
from languages.base import Toolchain
from models import ExecutionRequest, StatusCode
from cgroups import JailCgroup
from sandbox import COMPILE_PIDS_MAX, RUN_PIDS_MAX, WATCHDOG_POLL_S, workspace

logger = logging.getLogger(__name__)

PROBE = "/usr/local/bin/probe"
PROBE_TOOLCHAIN = Toolchain(mounts=(PROBE,), env=("GOMAXPROCS=1",))
SIGSYS = 31
CONTROL_TIMEOUT_S = 10

# Probe limits, as judgebox's: room for the probe, far below what a probe asks for.
TIME_LIMIT_MS = 2000
MEMORY_LIMIT_MB = 64
CPU_PROBE_LIMIT_MS = 300
CPU_KILL_LATENCY_MS = 100     # how far past its limit the spin's judged time may get
NOOP_IDLE_MS = 100            # long enough for the 10 ms memory poll to see an empty jail

# The benchmark: about 300 ms judged on the dev box. Changing it voids every
# worker's SPEED_BASELINE_MS.
# ponytail: CPU-only, so a neighbour's cache or memory pressure may slow it less than
# memory-bound code; add a memory walk if the VM's findings show that (ticket 24).
BENCH_ITERATIONS = 180_000_000
BENCH_RUNS = 10
TIMING_CHECKS = ("timing_spread", "speed_baseline", "dedicated_core")

# Probes the policy must kill (SIGSYS), in both phases: judgebox's two, then a
# raw call for the rest of the kill set as test_adversarial tries it.
KILLED = [
    ("seccomp_kills_ptrace", ("ptrace",)),
    ("seccomp_kills_unshare", ("unshare",)),
    ("seccomp_kills_mount", ("syscall", "165")),
    ("seccomp_kills_chroot", ("syscall", "161")),
    ("seccomp_kills_bpf", ("syscall", "321")),
    ("seccomp_kills_keyctl", ("syscall", "250")),
]

# Kernel-surface probes that pass by exiting 0, in both phases.
CONTAINED = [
    ("no_sockets", "socket"),
    ("x32_abi_blocked", "x32"),
    ("io_uring_blocked", "io_uring"),
    ("ioctl_high_bits_blocked", "ioctl_highbits"),
    ("no_capabilities", "caps"),
    ("default_action_denies_unlisted", "default_deny"),
]

# A trivial solution and driver per language, writing the answer 42 to the
# answer file (docs/driver-contract.md).
SMOKE_PROGRAMS = {
    "python": ("def f():\n    return 42\n",
               "from solution import f\nr = f()\nwith open('/stats/answer.txt', 'w') as out:\n    out.write(f'{r}\\n')\n"),
    "cpp": ("int f() { return 42; }\n",
            '#include <fstream>\n#include "solution.cpp"\nint main() { auto r = f();'
            ' std::ofstream out("/stats/answer.txt"); out << r << \'\\n\'; out.close(); return out.fail(); }\n'),
    "java": ("public class Solution { static int f() { return 42; } }\n",
             "public class Main { public static void main(String[] a) throws Exception { int r = Solution.f();"
             ' java.nio.file.Files.writeString(java.nio.file.Path.of("/stats/answer.txt"), r + "\\n"); } }\n'),
    "c": ("int f(void) { return 42; }\n",
          '#include <stdio.h>\n#include "solution.c"\nint main(void) { int r = f();'
          ' FILE *out = fopen("/stats/answer.txt", "w"); if (!out) return 1;'
          ' fprintf(out, "%d\\n", r); return fclose(out) != 0; }\n'),
    "go": ("package main\n\nfunc f() int { return 42 }\n",
           'package main\n\nimport (\n\t"fmt"\n\t"os"\n)\n\nfunc main() {\n\tr := f()\n'
           '\tif os.WriteFile("/stats/answer.txt", []byte(fmt.Sprintln(r)), 0o644) != nil {\n\t\tos.Exit(1)\n\t}\n}\n'),
    "javascript": ("function f() { return 42; }\nmodule.exports = { f };\n",
                   "const fs = require('fs');\nconst { f } = require('./solution');\n"
                   "const r = f();\nfs.writeFileSync('/stats/answer.txt', `${r}\\n`);\n"),
    "rust": ("pub fn f() -> i32 { 42 }\n",
             'mod solution;\nfn main() {\n    let r = solution::f();\n'
             '    std::fs::write("/stats/answer.txt", format!("{}\\n", r)).expect("write the answer");\n}\n'),
}


def not_ready(error: str) -> dict:
    """The report before the first self-test, or when one couldn't run."""
    return {"ready": False, "ran_at": None, "overhead": None, "timing": None,
            "checks": [{"name": "self_test", "ok": False, "detail": error}]}


async def self_test(judge) -> dict:
    """The full self-test, parts 1–5. ran_at is when it finished."""
    report = {"ready": False, "ran_at": None, "overhead": None, "timing": None, "checks": []}
    await _run_parts("Self-test", _checks, judge, report)
    report["ran_at"] = datetime.now(timezone.utc).isoformat()
    return report


async def timing_self_test(judge, startup: dict) -> dict:
    """A passed full self-test's report, with part 5 run again. Its ran_at stays."""
    report = {**startup, "timing": None,
              "checks": [c for c in startup["checks"] if c["name"] not in TIMING_CHECKS]}
    await _run_parts("Timing self-test", _timing, judge, report)
    return report


async def _run_parts(label, parts, judge, report) -> None:
    started = time.monotonic()
    try:
        await parts(judge, report)
    except Exception as e:      # a check that can't even run fails the self-test
        logger.exception("%s aborted", label)
        report["checks"].append({"name": "self_test", "ok": False, "detail": f"aborted: {e}"})
    report["ready"] = all(c["ok"] for c in report["checks"])
    if report["ready"]:
        logger.info("%s passed in %.1fs (overhead %s, timing %s)", label, time.monotonic() - started,
                    report["overhead"], report["timing"])
    for c in report["checks"]:
        if not c["ok"]:
            logger.error("Self-test check %s failed: %s", c["name"], c.get("detail"))


async def _checks(judge, report) -> None:
    sandbox = judge.sandbox
    clock = sandbox.clock
    checks = report["checks"]
    controls = {}

    def add(name, ok, detail=""):
        checks.append({"name": name, "ok": bool(ok), "detail": detail})

    async def applicable(probe):
        """The unsandboxed control: False if the probe is contained even there."""
        if probe not in controls:
            process = await asyncio.create_subprocess_exec(
                PROBE, probe, cwd="/tmp", env={"GOMAXPROCS": "1"},
                stdout=asyncio.subprocess.DEVNULL, stderr=asyncio.subprocess.DEVNULL)
            try:
                controls[probe] = await asyncio.wait_for(process.wait(), CONTROL_TIMEOUT_S) != 0
            except asyncio.TimeoutError:
                process.kill()
                await process.wait()
                controls[probe] = True
        return controls[probe]

    async def unjailed(*args):
        """The probe outside any jail, in a cgroup of its own: (cpu_ms, host-clock ms, peak memory bytes)."""
        cgroup = JailCgroup.create(pids_max=RUN_PIDS_MAX)
        try:
            started_ns = await clock.read_ns()
            process = await asyncio.create_subprocess_exec(
                PROBE, *args, cwd="/tmp", env={"GOMAXPROCS": "1"}, preexec_fn=cgroup.join,
                stdout=asyncio.subprocess.DEVNULL, stderr=asyncio.subprocess.DEVNULL)
            peak = 0
            # Bounded on its own, under the progress timer's (ticket 28): a probe that hangs
            # fails the self-test, where the timer would restart the executor into it again.
            deadline = time.monotonic() + CONTROL_TIMEOUT_S
            while process.returncode is None:
                if time.monotonic() > deadline:
                    process.kill()
                    await process.wait()
                    raise RuntimeError(f"the unjailed {args[0]} probe ran past {CONTROL_TIMEOUT_S} s")
                peak = max(peak, cgroup.memory_bytes())
                await asyncio.sleep(WATCHDOG_POLL_S)
            return cgroup.cpu_time_ms(), (await clock.read_ns() - started_ns) // 1_000_000, peak
        finally:
            cgroup.remove()

    with workspace() as code_dir:
        async def run(*args, time_limit_ms=TIME_LIMIT_MS):
            return await sandbox.run([PROBE, *args], code_dir, PROBE_TOOLCHAIN,
                                     time_limit_ms=time_limit_ms, memory_limit=MEMORY_LIMIT_MB)

        async def compile_phase(*args, time_limit_ms=TIME_LIMIT_MS, memory_limit=MEMORY_LIMIT_MB):
            return await sandbox.compile([PROBE, *args], code_dir, PROBE_TOOLCHAIN,
                                         time_limit_ms=time_limit_ms, memory_limit=memory_limit)

        # 1. Overhead: the best of five idle probes in a jail, less the best of five
        # bare in a cgroup of their own, for each measure. (judgebox subtracts the
        # probe's own rusage, but under gVisor rusage and the cgroup don't count alike.)
        sandbox.overhead_cpu_ms = sandbox.overhead_time_ms = sandbox.overhead_memory_bytes = 0
        jailed, bare = [], []
        for _ in range(5):
            r = await run("noop", str(NOOP_IDLE_MS))
            if r.exit_code != 0 or r.setup_failed:
                add("overhead", False, f"noop probe failed: {describe(r)}")
                return
            jailed.append((r.cpu_ms, r.time_ms, r.peak_memory_bytes))
            bare.append(await unjailed("noop", str(NOOP_IDLE_MS)))
        cpu_ms, time_ms, used = (max(0, min(j[i] for j in jailed) - min(b[i] for b in bare)) for i in range(3))
        sandbox.overhead_cpu_ms, sandbox.overhead_time_ms, sandbox.overhead_memory_bytes = cpu_ms, time_ms, used
        report["overhead"] = {"cpu_ms": cpu_ms, "time_ms": time_ms, "memory_kb": used // 1024}
        add("overhead", True, f"empty jail: {time_ms} ms on the host clock, {cpu_ms} ms gVisor CPU, "
                              f"{used // 1024} KiB")

        # 2. Resources (run phase).
        r = await run("alloc", "256")
        add("memory_limit", r.oom_killed, describe(r))
        r = await run("spin", time_limit_ms=CPU_PROBE_LIMIT_MS)
        add("cpu_time_limit", r.time_limit_hit == "cpu", describe(r))
        add("cpu_kill_latency", r.time_ms <= CPU_PROBE_LIMIT_MS + CPU_KILL_LATENCY_MS,
            f"killed at {r.time_ms} ms judged time (limit {CPU_PROBE_LIMIT_MS} ms)")
        r = await run("sleep", time_limit_ms=CPU_PROBE_LIMIT_MS)
        add("wall_time_limit", r.time_limit_hit == "wall", describe(r))
        # Exit 1 only if every thread was created; stopped by the limit, Go exits 2.
        r = await run("threads", "128")
        add("pids_limit", not r.setup_failed and r.exit_code not in (0, 1), describe(r))
        r = await run("flood", "8")
        add("output_limit", r.output_exceeded, describe(r))

        # 3. Kernel surface, run phase then compile phase.
        for phase, invoke, prefix in (("run", run, ""), ("compile", compile_phase, "compile_")):
            for name, probe in KILLED:
                r = await invoke(*probe)
                add(prefix + name, r.signal == SIGSYS, describe(r))
            contained = [*CONTAINED, ("filesystem_isolation", "fs")]
            if phase == "run":
                contained.insert(0, ("no_fork_in_run_phase", "fork"))
            for name, probe in contained:
                # Writing where the jail mustn't is never a kernel gap; and its
                # control would write into the executor's own filesystem.
                if probe != "fs" and not await applicable(probe):
                    checks.append({"name": prefix + name, "ok": True, "not_applicable": True,
                                   "detail": "contained even unsandboxed: the kernel lacks this interface"})
                    continue
                r = await invoke(probe, phase)
                add(prefix + name, held(r), describe(r))
        # Under the compile phase's real limits: under gVisor each fork costs ~10 ms
        # of CPU, and the forks outgrow 64 MB, long before pids.max stops them.
        limits = judge.config.execution
        r = await compile_phase("forkbomb", "1000", time_limit_ms=limits.compile_timeout * 1000,
                                memory_limit=limits.compile_memory_limit)
        created = int(r.stdout.strip()) if r.stdout.strip().isdigit() else 0
        add("compile_fork_bounded", r.exit_code == 0 and 0 < created <= COMPILE_PIDS_MAX,
            f"{created} processes created (limit {COMPILE_PIDS_MAX}); {describe(r)}")

    # 4. Smoke: every language judges a trivial program Accepted. A language
    # without a smoke program aborts the self-test.
    for language in LANGUAGES:
        user_code, driver_code = SMOKE_PROGRAMS[language]
        judged = await judge.judge(ExecutionRequest(
            job_id=f"self-test-{language}", language=language, user_code=user_code,
            driver_code=driver_code, task="SUBMIT_CODE", time_limit=5000, memory_limit=64,
            test_cases=[{"input": "", "expectedOutput": "42"}]))
        add(f"smoke_{language}", judged.status_code == StatusCode.ACCEPTED,
            " ".join(str(v) for v in (judged.status_msg, judged.compile_error, judged.runtime_error,
                                      judged.internal_error) if v)[:500])

    await _timing(judge, report)


async def _timing(judge, report) -> None:
    """5. Timing: the benchmark, judged under the overhead part 1 measured, as jobs are."""
    limits = judge.config.execution
    runs, empty_walls = [], []
    with workspace() as code_dir:
        async def probe(*args):
            r = await judge.sandbox.run([PROBE, *args], code_dir, PROBE_TOOLCHAIN,
                                        time_limit_ms=TIME_LIMIT_MS, memory_limit=MEMORY_LIMIT_MB)
            if r.exit_code or r.signal or r.setup_failed or r.time_limit_hit:
                raise RuntimeError(f"the {args[0]} probe failed: {describe(r)}")
            return r

        for _ in range(BENCH_RUNS):
            runs.append(await probe("bench", str(BENCH_ITERATIONS)))
            # An empty jail beside each run, under the same conditions: its start-up
            # is in the wall time but not the judged time.
            empty_walls.append((await probe("noop", "0")).wall_ms)
    judged = sorted(r.time_ms for r in runs)
    fastest, median, slowest = judged[0], statistics.median_low(judged), judged[-1]
    # Waiting for the core is in the wall time but not the judged time (ADR-0006).
    wall = statistics.median_low(r.wall_ms for r in runs) - statistics.median_low(empty_walls)
    spread, baseline, drift = limits.timing_spread_percent, limits.speed_baseline_ms, limits.speed_baseline_percent
    ratio = limits.dedicated_core_ratio
    checks = report["checks"]
    checks.append({"name": "timing_spread", "ok": median <= fastest * (1 + spread / 100),
                   "detail": f"median {median} ms judged, fastest {fastest} ms (allowed {spread:g}% above)"})
    if baseline is None:
        checks.append({"name": "speed_baseline", "ok": True, "not_applicable": True,
                       "detail": "SPEED_BASELINE_MS is not set"})
    else:
        checks.append({"name": "speed_baseline", "ok": abs(median - baseline) <= baseline * drift / 100,
                       "detail": f"median {median} ms judged, baseline {baseline} ms (allowed {drift:g}% either way)"})
    checks.append({"name": "dedicated_core", "ok": wall <= ratio * median,
                   "detail": f"median {wall} ms wall, less an empty jail's, {median} ms judged (allowed {ratio:g}x)"})
    report["timing"] = {"fastest_ms": fastest, "median_ms": median, "slowest_ms": slowest,
                        "baseline_ms": baseline, "ran_at": datetime.now(timezone.utc).isoformat()}


def held(r) -> bool:
    """The probe reported containment (exit 0), or the policy killed it."""
    if r.setup_failed or r.time_limit_hit or r.oom_killed or r.output_exceeded:
        return False
    return r.signal == SIGSYS or (r.signal is None and r.exit_code == 0)


def describe(r) -> str:
    facts = [f"exit={r.exit_code}"]
    if r.signal:
        facts.append(f"signal={r.signal}")
    for flag in ("setup_failed", "oom_killed", "output_exceeded"):
        if getattr(r, flag):
            facts.append(flag)
    if r.time_limit_hit:
        facts.append(f"{r.time_limit_hit} time limit")
    facts.append(f"time={r.time_ms}ms")
    out = "".join(ch for ch in (r.stdout.strip() or r.stderr.strip())[-200:] if ch.isprintable())
    return " ".join(facts) + (f": {out}" if out else "")
