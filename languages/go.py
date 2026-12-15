import os
from typing import List

from languages.base import BaseLanguage, STACK_MB, Toolchain

GOROOT = "/usr/local/go"
GO_TOOL_DIR = f"{GOROOT}/pkg/tool/linux_amd64"
# The standard library, compiled once at image build (Dockerfile): an importcfg naming
# each package's archive. Read-only, so no build cache is shared between jobs.
GO_STD = "/opt/go-std"
IMPORTCFG = f"{GO_STD}/importcfg"
# Beside the driver: Go's goroutine stacks live on the heap, capped at 1 GB unless set,
# so this sets the 64 MB stack (STACK_MB). Compiled first, so its init runs before any
# of the program's, which may raise it. The import is named so that no program's own
# package-level name (a `debug` flag, say) clashes with it.
STACK_FILE = "stack_limit.go"
STACK_SOURCE = ('package main\n\nimport worker_debug "runtime/debug"\n\n'
                f"func init() {{ worker_debug.SetMaxStack({STACK_MB} << 20) }}\n")


class GoLanguage(BaseLanguage):
    """
    Layout in code_dir:  solution.go (user), main.go (driver) and stack_limit.go (the
    worker's), all package main; main.a (compiled package), main (static binary).
    Compiled and linked directly against the prebuilt standard library: about a
    second, where `go build` with an empty cache spends ~10 s rebuilding it.
    """
    compile_toolchain = Toolchain(mounts=(GOROOT, GO_STD), env=(f"GOROOT={GOROOT}",))
    # Static: the run jail holds nothing but the workspace. One P, so the scheduler and
    # GC don't size themselves to whatever CPU count the jail reports.
    run_toolchain = Toolchain(env=("GOMAXPROCS=1",))
    # Garbage collected and bounds-checked: judgebox's x1.5, and its measured 8 MB of runtime.
    time_multiplier = 1.5
    memory_baseline_mb = 8
    oom_error_markers = ("runtime: out of memory",)   # "fatal error: ...", exit 2
    # A runtime panic's kind without its details ("index out of range [5] with length 3"),
    # else any other panic is just "panic".
    error_name_pattern = r"^(?:panic: (runtime error: [a-z :]*[a-z])|(panic): )"
    stack_overflow_pattern = r"^fatal error: stack overflow"

    @property
    def name(self) -> str:
        return "Go"

    def write_files(self, code_dir: str, user_code: str, driver_code: str) -> None:
        with open(os.path.join(code_dir, "solution.go"), "w") as f:
            f.write(user_code)
        with open(os.path.join(code_dir, "main.go"), "w") as f:
            f.write(driver_code)
        with open(os.path.join(code_dir, STACK_FILE), "w") as f:
            f.write(STACK_SOURCE)

    def compile_commands(self) -> List[List[str]]:
        # cwd=/code. -complete: no assembly files, so every function needs a body.
        return [
            [f"{GO_TOOL_DIR}/compile", "-p", "main", "-complete", "-importcfg", IMPORTCFG,
             "-pack", "-o", "main.a", STACK_FILE, "main.go", "solution.go"],
            [f"{GO_TOOL_DIR}/link", "-s", "-w", "-buildmode=exe", "-importcfg", IMPORTCFG,
             "-o", "main", "main.a"],
        ]

    def run_command(self, memory_limit_mb: int) -> List[str]:
        return ["/code/main"]

    def version_command(self) -> List[str]:
        return [f"{GO_TOOL_DIR}/compile", "-V"]
