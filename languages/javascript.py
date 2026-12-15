import os
from typing import List

from languages.base import BaseLanguage, SHARED_LIBS, STACK_MB, Toolchain

NODE = "/opt/node/bin/node"
# No UV_USE_IO_URING=0 (judgebox sets it): libuv probes io_uring at startup either
# way (profiled, ticket 12), and seccomp answers ENOSYS.
TOOLCHAIN = Toolchain(mounts=(NODE, *SHARED_LIBS))
# V8's own recursion limit (--stack-size, in KB) sits this far under the 64 MB stack
# rlimit, so an overflow is V8's RangeError, never a SIGSEGV. Measured in the run jail
# (dev box, 2026-12-01) on 17 overflow shapes (plain, many locals or arguments, through
# map, apply, sort, replace, JSON.stringify, a getter, toString, a Proxy, constructors,
# eval): all threw RangeError at 20 KB under the rlimit; at 16 KB one was killed, and
# at 4 KB all but one segfaulted. 1 MB is 50x what they needed.
STACK_HEADROOM_KB = 1024


class JavaScriptLanguage(BaseLanguage):
    """
    Layout in code_dir:  solution.js (user, CommonJS: module.exports), main.js
    (driver, require('./solution')). The compile step is `node --check` on each
    file, so a syntax error is a Compile Error carrying Node's message.
    """
    compile_toolchain = TOOLCHAIN
    run_toolchain = TOOLCHAIN
    # JIT-compiled: judgebox's x2. An empty program peaks at ~117 MB under gVisor
    # (~108 MB above an empty jail; measured, ticket 12), which judgebox's 64 doesn't
    # cover. CALIBRATE confirmed it: 109 MB above an empty jail (ticket 16).
    time_multiplier = 2.0
    memory_baseline_mb = 128
    # V8's own "FATAL ERROR: ... JavaScript heap out of memory". With the heap as large
    # as the limit, the memory watch usually kills a heap blow-up first (MLE either way).
    oom_error_markers = ("JavaScript heap out of memory",)
    # "TypeError: Cannot read properties of null", "AssertionError [ERR_ASSERTION]: ..."
    error_name_pattern = r"^(\w*Error)(?: \[\w+\])?(?::|$)"
    # Not every RangeError: "Invalid array length" is one too.
    stack_overflow_pattern = r"^RangeError: Maximum call stack size exceeded"

    @property
    def name(self) -> str:
        return "JavaScript"

    def write_files(self, code_dir: str, user_code: str, driver_code: str) -> None:
        with open(os.path.join(code_dir, "solution.js"), "w") as f:
            f.write(user_code)
        with open(os.path.join(code_dir, "main.js"), "w") as f:
            f.write(driver_code)

    def compile_commands(self) -> List[List[str]]:
        # --check parses one file without running it, so one command per file.
        return [[NODE, "--check", "solution.js"], [NODE, "--check", "main.js"]]

    def run_command(self, memory_limit_mb: int) -> List[str]:
        # Heap = the limit, as Java's -Xmx: V8 can't size it itself without /proc and /sys.
        # --stack-size: V8's recursion limit (its default is under 1 MB), under the 64 MB stack.
        # One V8 worker thread, so GC work stays on the solution's thread.
        return [NODE, f"--max-old-space-size={memory_limit_mb}",
                f"--stack-size={STACK_MB * 1024 - STACK_HEADROOM_KB}", "--v8-pool-size=1", "/code/main.js"]

    def version_command(self) -> List[str]:
        return [NODE, "--version"]
