from typing import List

from languages.base import BaseLanguage, SHARED_LIBS, Toolchain

# The bind follows the symlink, so the jail's /usr/bin/python3 is the interpreter itself.
TOOLCHAIN = Toolchain(mounts=("/usr/bin/python3", "/usr/lib/python3.12", *SHARED_LIBS))
# Python's share of the 64 MB stack (STACK_MB), as a depth: its frames live on the heap,
# so its limit is a count. Measured in the run jail (dev box, 2026-12-01): d(n) =
# d(n - 1) + 1 peaks at 11 MB at depth 0 and 149 MB at 10^6, 138 MB per million
# frames, so 64 MB is about 464,000. An overflow costs about twice that, as its
# traceback holds every frame: this d(n) peaks at 134 MB, a Runtime Error from a budget
# of about 120 MB. Frames with a few more locals peak at 148-190 MB, Memory Limit
# Exceeded even at the 128 MB cap. A program may raise the limit with
# sys.setrecursionlimit; memory is the ceiling. Recursion through C code, such as a
# functools.cache wrapper, also counts against 3.12's fixed C recursion limit
# (Py_C_RECURSION_LIMIT, 10,000 C calls), which setrecursionlimit doesn't raise: a
# cached d(n) spends three a level and stops at 3,330.
RECURSION_LIMIT = 460_000


class PythonLanguage(BaseLanguage):
    """
    Layout in code_dir:  solution.py (user), main.py (driver). The compile step
    only checks syntax (byte-compiling, nothing runs), so a syntax error is a
    Compile Error carrying the interpreter's message.
    """
    compile_toolchain = TOOLCHAIN
    run_toolchain = TOOLCHAIN
    # CPython ~3x compiled C++ on typical judge work; interpreter ~10-15 MB baseline.
    time_multiplier = 3.0
    memory_baseline_mb = 16
    oom_error_markers = ("MemoryError",)   # malloc / rlimit_as exhaustion
    # The unindented line ending a traceback: "IndexError: ...", "solution.Boom: ...".
    error_name_pattern = r"^Traceback \(most recent call last\):\n(?:[ \t].*\n)*([A-Za-z_][\w.<>]*)(?::|$)"
    stack_overflow_pattern = r"^RecursionError\b"

    @property
    def name(self) -> str:
        return "Python"

    def write_files(self, code_dir: str, user_code: str, driver_code: str) -> None:
        import os
        with open(os.path.join(code_dir, "solution.py"), "w") as f:
            f.write(user_code)
        with open(os.path.join(code_dir, "main.py"), "w") as f:
            f.write(driver_code)

    def compile_commands(self) -> List[List[str]]:
        # Leaves the .pyc files in /code, where the run phase's import reuses them.
        return [["/usr/bin/python3", "-m", "py_compile", "main.py", "solution.py"]]

    def run_command(self, memory_limit_mb: int) -> List[str]:
        # -u: unbuffered, so debug prints survive a TLE/MLE SIGKILL and reach the report.
        # The driver runs as __main__ under the fixed recursion limit.
        return ["/usr/bin/python3", "-u", "-c",
                f"import runpy, sys; sys.setrecursionlimit({RECURSION_LIMIT}); "
                "runpy.run_path('/code/main.py', run_name='__main__')"]

    def version_command(self) -> List[str]:
        return ["/usr/bin/python3", "--version"]
