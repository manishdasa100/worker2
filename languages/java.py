import os
from typing import List

from languages.base import BaseLanguage, SHARED_LIBS, STACK_MB, Toolchain

JAVA_PATH = os.environ.get("JAVA_PATH", "/usr/lib/jvm/java-21-openjdk-amd64/bin/java")
JAVAC_PATH = os.path.join(os.path.dirname(JAVA_PATH), "javac")
JAVA_HOME = os.path.dirname(os.path.dirname(JAVA_PATH))
TOOLCHAIN = Toolchain(
    # The JDK's lib/jvm.cfg and conf/ are symlinks into /etc/java-21-openjdk.
    mounts=(JAVA_HOME, "/etc/java-21-openjdk", *SHARED_LIBS),
    # java and javac find libjli.so through $ORIGIN, which the loader resolves
    # from /proc/self/exe; jails have no /proc, so name the directory.
    env=(f"LD_LIBRARY_PATH={JAVA_HOME}/lib",))


class JavaLanguage(BaseLanguage):
    """
    Layout in code_dir:  Solution.java (user), Main.java (driver), *.class (compiled).
    Compiled inside the jail with javac; run with java -cp /code Main.
    """
    compile_toolchain = TOOLCHAIN
    run_toolchain = TOOLCHAIN
    # JIT-compiled: ~2x the C++ budget absorbs JVM startup (~100-250ms) + warmup.
    # An empty main peaks at ~180 MB under gVisor (measured, ticket 07; flags
    # barely move it), so judgebox's 192. CALIBRATE confirmed it: 174 MB above an empty jail (ticket 16).
    time_multiplier = 2.0
    memory_baseline_mb = 192
    oom_error_markers = ("java.lang.OutOfMemoryError",)   # heap death below cgroup limit, exit 1
    error_name_pattern = r'^Exception in thread "[^"]*" ([\w.$]+)'
    stack_overflow_pattern = r'^Exception in thread "[^"]*" java\.lang\.StackOverflowError\b'

    @property
    def name(self) -> str:
        return "Java"

    def write_files(self, code_dir: str, user_code: str, driver_code: str) -> None:
        with open(os.path.join(code_dir, "Solution.java"), "w") as f:
            f.write(user_code)
        with open(os.path.join(code_dir, "Main.java"), "w") as f:
            f.write(driver_code)

    def compile_commands(self) -> List[List[str]]:
        # cwd=/code inside the jail; writes *.class there for the run jail.
        return [[JAVAC_PATH, "Main.java", "Solution.java"]]

    def run_command(self, memory_limit_mb: int) -> List[str]:
        # -Xmx = the cgroup limit, so heap+overhead crosses the cgroup ceiling and
        # memory-hungry solutions die by cgroup OOM (-> MLE) rather than an
        # artificially small heap aborting far below it. The JVM can't self-size
        # (/sys isn't mounted), so set it explicitly.
        # SerialGC + one processor: no GC/JIT thread pools sized to the host's
        # cores, so CPU time and startup memory belong to the solution.
        # -Xss: the 64 MB stack (STACK_MB) for main, which the launcher runs in a thread of
        # that size, and for every thread that asks for no size of its own.
        # No reserved stack zone (JEP 270: spare stack for java.util.concurrent's critical
        # sections). With it, a stack overflow unwinding through compiled frames keeps ~80
        # bytes of thread arena per frame until caught: 64 MB of frames took 309 MB more and
        # 2.5 s to unwind, so endless recursion was Memory Limit Exceeded at a 128 MB budget.
        # Without it, 0.8 s and only the stack's own memory (native memory tracking, under
        # gVisor and natively, 2026-12-01). The cost: a program that overflows inside a lock's
        # critical section and catches the error may find the lock broken.
        return [
            JAVA_PATH,
            "-XX:+UseSerialGC", "-XX:ActiveProcessorCount=1", "-XX:-UsePerfData",
            "-Xms8m", f"-Xmx{memory_limit_mb}m", f"-Xss{STACK_MB}m", "-XX:StackReservedPages=0",
            "-XX:MaxMetaspaceSize=64m",
            "-cp", "/code", "Main",
        ]

    def version_command(self) -> List[str]:
        return [JAVA_PATH, "-version"]   # prints to stderr
