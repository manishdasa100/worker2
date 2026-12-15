"""
Language handler interface.

A handler is declarative — it does NOT run subprocesses. It says:
  1. how to lay source files out in the code dir   (write_files)
  2. the commands that compile them, in order       (compile_commands)
  3. the command that runs them                      (run_command)
  4. how to probe its runtime version                (version_command, for CALIBRATE)

Compile and run commands execute INSIDE the jail (cwd=/code, the
code dir bind-mounted there) — so paths are sandbox-internal (/code/..., or
relative to /code). The judge orchestrates: sandbox.compile() on each compile command
in turn, then sandbox.run(run_command()). This is the worker2 change that closes the
host-side compile hole: the compiler never runs on the host.

What a jail of each phase gets besides the workspace, as a Toolchain:
  compile_toolchain   — what the compile command needs.
  run_toolchain       — what the run command needs. Static binaries need nothing.

Per-language fairness knobs (applied by the judge):
  time_multiplier     — the request's time budget is calibrated for compiled
                        speed; slower runtimes get budget x this so the same
                        algorithm passes in every language (standard judge convention).
  memory_baseline_mb  — added to the request's memory limit so "128 MB" means
                        128 MB usable by the solution, not minus runtime overhead.
  oom_error_markers   — stderr substrings meaning the RUNTIME itself reported
                        memory exhaustion (e.g. JVM OutOfMemoryError exits 1
                        before the cgroup OOM killer). Lets the judge class it MLE.
  error_name_pattern  — regex (multiline) finding a runtime error's name in stderr;
                        the text of the group that matched (one, or one per alternative)
                        in its last match is added to a Runtime Error's reason
                        ("exit code 1: IndexError"). None: no names.
  stack_overflow_pattern — regex (multiline) for the line the runtime prints when the
                        stack runs out. When it is the error that ended the program
                        (the last in stderr), the reason names "stack limit exceeded"
                        instead. None: an overflow looks like any other crash.

Every language gets the same stack, STACK_MB, in the run phase: C, C++ and Rust
from the jail's stack rlimit, the other runtimes sized to match (ticket 26).
"""
from abc import ABC, abstractmethod
from dataclasses import dataclass
from typing import List, Optional

LOADER = "/lib64/ld-linux-x86-64.so.2"
# What any dynamically linked program needs: the loader and the shared libraries.
SHARED_LIBS = (LOADER, "/usr/lib/x86_64-linux-gnu")
# The run phase's stack in every language: sandbox/run.cfg's rlimit_stack.
STACK_MB = 64


@dataclass(frozen=True)
class Toolchain:
    mounts: tuple = ()   # paths bound read-only, at the same path inside the jail
    env: tuple = ()      # extra "NAME=value" variables


class BaseLanguage(ABC):
    compile_toolchain = Toolchain()
    run_toolchain = Toolchain()
    time_multiplier: float = 1.0
    memory_baseline_mb: int = 0
    oom_error_markers: tuple = ()
    error_name_pattern: Optional[str] = None
    stack_overflow_pattern: Optional[str] = None

    @property
    @abstractmethod
    def name(self) -> str:
        ...

    @abstractmethod
    def write_files(self, code_dir: str, user_code: str, driver_code: str) -> None:
        ...

    @abstractmethod
    def compile_commands(self) -> List[List[str]]:
        """Compile commands, each run in a fresh compile jail over the same workspace; the first to fail ends the compile. Empty if nothing to compile."""
        ...

    @abstractmethod
    def run_command(self, memory_limit_mb: int) -> List[str]:
        """
        Command to run inside the jail. memory_limit_mb is the enforced cgroup
        limit — languages that must size their own heap derive it from this
        (Java sets -Xmx to it so heap death lands as a cgroup OOM => MLE).
        """
        ...

    @abstractmethod
    def version_command(self) -> List[str]:
        """Host-side command printing the runtime/compiler version (CALIBRATE metadata)."""
        ...
