"""
The smallest run-phase address-space limit (rlimit_as in sandbox/run.cfg) each
language starts and runs under, so the value there rests on a measurement. Re-run
after any base-image, toolchain or gVisor upgrade, or a change to a language's run
command or the memory limits:

    .venv/bin/python tools/measure_rlimit_as.py

Runs inside the executor image under runsc, through the executor's own judge and
jail. Per language, one program allocates and touches N MB (N from stdin): N = 0 is
the empty program; N = 80% of the enforced limit less the memory baseline is one using
its full budget (all of it would be killed by the memory watch first). Each runs at the
largest enforced limit (the 128 MB budget cap plus the baseline) and at CALIBRATE's,
bisecting rlimit_as to 16 MB. A row reading "FAILS at 16384" is a broken program,
not a value. Needs Docker.
"""
import asyncio
import os
import re
import subprocess
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
IMAGE = os.environ.get("EXECUTOR_IMAGE", "codinglemons-executor")
RUNTIME = os.environ.get("EXECUTOR_RUNTIME", "runsc-executor")
STEP_MB, HIGH_MB = 16, 16384

# (solution, driver): f(n) allocates and touches n MB, then returns 42.
PROGRAMS = {
    "c": ("#include <stdlib.h>\n#include <string.h>\n"
          "int f(long n) { char* p = malloc((n << 20) + 1); memset(p, 1, (n << 20) + 1); return p[n << 20] + 41; }\n",
          '#include <stdio.h>\n#include "solution.c"\n'
          'int main(void) { long n; scanf("%ld", &n); printf("%d\\n", f(n)); return 0; }\n'),
    "cpp": ("#include <vector>\nint f(long n) { std::vector<char> v((n << 20) + 1, 1); return v[n << 20] + 41; }\n",
            '#include <iostream>\n#include "solution.cpp"\n'
            "int main() { long n; std::cin >> n; std::cout << f(n) << std::endl; }\n"),
    "python": ("def f(n):\n    x = b' ' * (n << 20)\n    return 42 if len(x) == n << 20 else 0\n",
               "from solution import f\nprint(f(int(input())))\n"),
    "java": ("public class Solution { static int f(int n) { byte[][] a = new byte[n][];"
             " for (int i = 0; i < n; i++) a[i] = new byte[1 << 20]; return a.length == n ? 42 : 0; } }\n",
             "public class Main { public static void main(String[] a) {"
             " System.out.println(Solution.f(new java.util.Scanner(System.in).nextInt())); } }\n"),
    "go": ("package main\n\nfunc f(n int) int {\nb := make([]byte, n<<20+1)\n"
           "for i := 0; i < len(b); i += 4096 {\nb[i] = 1\n}\nreturn int(b[0]) + 41\n}\n",
           'package main\n\nimport "fmt"\n\nfunc main() {\nvar n int\nfmt.Scan(&n)\nfmt.Println(f(n))\n}\n'),
    "javascript": ("function f(n) { const a = []; for (let i = 0; i < n; i++) a.push(Buffer.alloc(1 << 20, 1));"
                   " return a.length === n ? 42 : 0; }\nmodule.exports = { f };\n",
                   "const { f } = require('./solution');\n"
                   "console.log(f(parseInt(require('fs').readFileSync(0, 'utf8'))));\n"),
    "rust": ("pub fn f(n: usize) -> i32 {\n    let v = vec![1u8; (n << 20) + 1];\n"
             "    std::hint::black_box(&v);\n    v[n << 20] as i32 + 41\n}\n",
             "mod solution;\n\nfn main() {\n    let mut s = String::new();\n"
             "    std::io::stdin().read_line(&mut s).unwrap();\n"
             '    println!("{}", solution::f(s.trim().parse().unwrap()));\n}\n'),
}


def on_host() -> None:
    if "EXECUTOR_IMAGE" not in os.environ:     # a pulled image runs as it is (README "Deploying")
        subprocess.run(["docker", "build", "-q", "--network=host", "-t", IMAGE, ROOT],
                       check=True, stdout=subprocess.DEVNULL)
    subprocess.run(["docker", "run", "--rm", f"--runtime={RUNTIME}", "--network=none", "--cap-add=SYS_ADMIN",
                    "--cpuset-cpus=1", "-v", f"{HERE}:/tools:ro", IMAGE,
                    "python3", "-u", "/tools/measure_rlimit_as.py", "--in-container"], check=True)


async def in_container() -> None:
    sys.path.insert(0, "/opt/executor")
    from config import load_config
    from judge import Judge
    from languages import get_language
    from sandbox import workspace

    class StillClock:
        """No consumer serves a host clock here. Only memory is measured, so the judged
        time stays 0 and only the wall limit applies."""
        async def read_ns(self):
            return 0

    config = load_config(env_file=None)
    judge = Judge(config)
    judge.sandbox.clock = StillClock()
    with open(config.sandbox.run_config_path) as f:
        run_cfg = f.read()
    cfg_path = "/tmp/run-rlimit-as.cfg"   # a throwaway container

    async def runs(lang, code_dir, memory_limit, n, rlimit_as):
        with open(cfg_path, "w") as f:
            f.write(re.sub(r"(?m)^rlimit_as: \d+$", f"rlimit_as: {rlimit_as}", run_cfg))
        judge.sandbox.config.run_config_path = cfg_path
        sr = await judge.sandbox.run(command=lang.run_command(memory_limit), code_dir=code_dir,
                                     toolchain=lang.run_toolchain, stdin_data=f"{n}\n",
                                     time_limit_ms=5000, memory_limit=memory_limit)
        return sr.exit_code == 0 and not sr.oom_killed and sr.stdout.split()[-1:] == ["42"]

    print(f"{'language':<11} {'memory limit':>12} {'alloc MB':>8} {'min rlimit_as MB':>16}")
    for name, (solution, driver) in PROGRAMS.items():
        lang = get_language(name)
        with workspace() as code_dir:
            lang.write_files(code_dir, solution, driver)
            outcome = await judge._compile(lang, code_dir)
            assert outcome.ok, outcome.error_message
            for memory_limit in (config.execution.default_memory_limit + lang.memory_baseline_mb,
                                 config.execution.calibration_memory_limit):
                for n in (0, int((memory_limit - lang.memory_baseline_mb) * 0.8)):
                    if not await runs(lang, code_dir, memory_limit, n, HIGH_MB):
                        print(f"{name:<11} {memory_limit:>12} {n:>8} {'FAILS at ' + str(HIGH_MB):>16}")
                        continue
                    low, high = 0, HIGH_MB          # fails at low, passes at high
                    while high - low > STEP_MB:
                        mid = (low + high) // 2
                        low, high = (low, mid) if await runs(lang, code_dir, memory_limit, n, mid) else (mid, high)
                    print(f"{name:<11} {memory_limit:>12} {n:>8} {high:>16}")


if __name__ == "__main__":
    if "--in-container" in sys.argv:
        asyncio.run(in_container())
    else:
        on_host()
