"""
The slowest compile, in host-clock time (ticket 30). COMPILE_TIMEOUT must stay at
least 3x above it. Re-run after any toolchain, gVisor or base-image upgrade:

    .venv/bin/python tools/measure_compiles.py

Compiles each language's smoke program (selftest.py), each calibration reference in
tests/test_executor.py (every language's ACC solution, and the C++ loop), and the load
test's C++ program, whose driver includes <bits/stdc++.h>. Each compiles RUNS times,
through the executor's own compile phase (judge._compile). It reads the host clock
around the whole phase, so each reading also holds the executor's own work and an
empty jail's cost for every step: a little high, the safe way. Runs in the executor
image as tools/measure_backstops.py does. Needs Docker.
"""
import asyncio
import json
import statistics
import sys

from measure_backstops import ROOT, judge_with_clock, on_host

RUNS = 5
PROGRAMS = "programs.json"


def programs() -> list:
    sys.path.insert(0, ROOT)
    from load_test import PROGRAMS as LOAD_TEST_PROGRAMS
    from selftest import SMOKE_PROGRAMS
    from tests.test_executor import CPP_DRIVER, MATRIX, ONE_SECOND_LOOP
    return ([(f"smoke {language}", language, *code) for language, code in SMOKE_PROGRAMS.items()]
            + [(f"reference {language}", language, solutions["ACC"], driver)
               for language, (driver, solutions) in MATRIX.items()]
            + [("reference cpp loop", "cpp", ONE_SECOND_LOOP, CPP_DRIVER),
               # Last: a compile that times out ends the script, and this is the likeliest to.
               ("bits/stdc++.h cpp", "cpp", *LOAD_TEST_PROGRAMS["cpp"])])


async def in_container() -> None:
    judge = await judge_with_clock()
    from languages import get_language
    from sandbox import workspace

    clock = judge.sandbox.clock
    with open(f"/run/executor/{PROGRAMS}") as f:
        compiles = json.load(f)
    slowest = 0
    print(f"{RUNS} compiles each, host-clock ms: fastest, median, slowest")
    for name, language, user_code, driver_code in compiles:
        lang = get_language(language)
        times = []
        for _ in range(RUNS):
            with workspace() as code_dir:
                lang.write_files(code_dir, user_code, driver_code)
                started_ns = await clock.read_ns()
                outcome = await judge._compile(lang, code_dir)
                times.append((await clock.read_ns() - started_ns) // 1_000_000)
            assert outcome.ok, (name, outcome.error_message)
        slowest = max(slowest, *times)
        print(f"{name:<22} {min(times):>6} {statistics.median_low(times):>6} {max(times):>6}")
    limit_ms = judge.config.execution.compile_timeout * 1000
    print(f"slowest: {slowest} ms. COMPILE_TIMEOUT ({limit_ms} ms) is {limit_ms / slowest:.1f}x that; "
          f"it must be at least 3x.")


if __name__ == "__main__":
    if "--in-container" in sys.argv:
        asyncio.run(in_container())
    else:
        on_host(__file__, {PROGRAMS: json.dumps(programs())})
