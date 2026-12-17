"""
Seam A: jobs judged by a real executor container under runsc.
    .venv/bin/python -m unittest tests.test_executor -v   (needs Docker; see executor_harness)

Two places reach past the socket, as the spec allows (ticket 29): TestHungNsjail
stops nsjail from inside the container and lists what is left there, and
TestNsjailBackstops runs nsjail directly, since the watchdog always acts first.
"""
import os
import subprocess
import sys
import time
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from tests.executor_harness import ExecutorContainer

# Every driver writes its answer to the answer file after the user code returns
# (docs/driver-contract.md); anything printed is debug output.
PY_ANSWER = "with open('/stats/answer.txt', 'w') as out:\n    out.write(f'{r}\\n')\n"
ADD = "def add(a,b):\n    return a+b\n"
ADD_DRIVER = "from solution import add\na,b=map(int,input().split())\nr = add(a,b)\n" + PY_ANSWER
F_DRIVER = "from solution import f\nr = f()\n" + PY_ANSWER
CASES = [{"input": "3 4", "expectedOutput": "7"}, {"input": "10 -2", "expectedOutput": "8"}]
# Today's report shape: the backend parses exactly these fields.
REPORT_FIELDS = {"execution_id", "language", "task", "status_code", "status_msg", "total_testcases",
                 "total_correct", "runtime_ms", "memory_mb", "test_results", "failed_testcase",
                 "compile_error", "runtime_error", "internal_error", "calibration", "created_at"}
OUTPUT_CAP = 262144     # MAX_OUTPUT_BYTES default
# CPU a runtime burns before its own clock starts (JVM startup under systrap). The
# self-test takes an empty jail's share off every reading; the runtime's stays.
JAIL_CPU_OVERHEAD_MS = 500

executor = None


def setUpModule():
    global executor
    # No timing self-test while this module runs (test_selftest covers them): one during
    # the hog test or a clock swap would leave the executor not ready for an interval.
    executor = ExecutorContainer(docker_args=("-e", "SELF_TEST_INTERVAL_S=86400")).__enter__()


def tearDownModule():
    executor.__exit__()


def job(language, user_code, driver_code, task="SUBMIT_CODE", time_limit=1000,
        memory_limit=64, test_cases=({"input": "", "expectedOutput": "42"},), **extra):
    return dict(job_id=f"seam-a-{os.urandom(4).hex()}", language=language, user_code=user_code,
                driver_code=driver_code, task=task, time_limit=time_limit,
                memory_limit=memory_limit, test_cases=list(test_cases), **extra)


def python_job(user_code, driver_code=F_DRIVER, **kw):
    return job("python", user_code, driver_code, **kw)


def reruns(job):
    """How many times the executor logged running one of the job's test cases again (ticket 23)."""
    return sum(f"[{job['job_id']}] " in line and "running it again" in line
               for line in executor.logs().splitlines())


CPP_DRIVER = ('#include <fstream>\n#include "solution.cpp"\nint main() { auto r = f();'
              ' std::ofstream out("/stats/answer.txt"); out << r << \'\\n\'; out.close(); return out.fail(); }\n')
def cpp_loop(iterations):
    """A C++ solution that adds up `iterations` numbers and returns 42."""
    return ("int f() { volatile unsigned long s = 0;"
            f" for (unsigned long i = 0; i < {iterations}UL; i++) s += i; return s ? 42 : 0; }}\n")


JAVA_WRITE = 'java.nio.file.Files.writeString(java.nio.file.Path.of("/stats/answer.txt"), r + "\\n");'
JAVA_DRIVER = ("public class Main { public static void main(String[] a) throws Exception { int r = Solution.f(); "
               + JAVA_WRITE + " } }\n")
C_DRIVER = ('#include <stdio.h>\n#include "solution.c"\nint main(void) { int r = f();'
            ' FILE *out = fopen("/stats/answer.txt", "w"); if (!out) return 1;'
            ' fprintf(out, "%d\\n", r); return fclose(out) != 0; }\n')
GO_DRIVER = ('package main\n\nimport (\n\t"fmt"\n\t"os"\n)\n\nfunc main() {\n\tr := f()\n'
             '\tif os.WriteFile("/stats/answer.txt", []byte(fmt.Sprintln(r)), 0o644) != nil {\n\t\tos.Exit(1)\n\t}\n}\n')
JS_DRIVER = ("const fs = require('fs');\nconst { f } = require('./solution');\n"
             "const r = f();\nfs.writeFileSync('/stats/answer.txt', `${r}\\n`);\n")
RUST_DRIVER = ('mod solution;\n\nfn main() {\n    let r = solution::f();\n'
               '    std::fs::write("/stats/answer.txt", format!("{}\\n", r)).expect("write the answer");\n}\n')


def java_solution(body):
    return "public class Solution { static int f() { " + body + " } }\n"


def go_solution(body):
    return "package main\n\nfunc f() int {\n" + body + "\n}\n"


def js_solution(body):
    return "function f() {\n" + body + "\n}\nmodule.exports = { f };\n"


def rust_solution(body):
    return "pub fn f() -> i32 {\n" + body + "\n}\n"


# Per language: its driver and one solution per verdict. "MLE-cgroup" is killed by the
# executor's memory watch, so stderr carries no runtime marker; "MLE-runtime" is the
# runtime's own out-of-memory error, so it does.
MATRIX = {
    "python": (F_DRIVER, {
        "ACC": "def f():\n    return 42\n",
        "WA": "def f():\n    return 41\n",
        "TLE": "def f():\n    while True: pass\n",
        "MLE-cgroup": "def f():\n    x = ' ' * (200 << 20)\n    return 42 if x else 0\n",
        "MLE-runtime": "def f():\n    x = 'x' * 10**12\n    return 42\n",
        "RE": "def f():\n    raise ValueError('boom')\n",
        "CE": "def f(:\n    return 42\n",
    }),
    "cpp": (CPP_DRIVER, {
        "ACC": "int f() { return 42; }\n",
        "WA": "int f() { return 41; }\n",
        "TLE": "int f() { volatile long i = 0; while (true) i++; }\n",
        "MLE-cgroup": "#include <vector>\nint f() { std::vector<char> v(200 << 20, 1);"
                      " volatile char* p = v.data(); return p[100 << 20] + 41; }\n",
        "MLE-runtime": "#include <cstddef>\nint f() { volatile std::size_t n = 1ULL << 40;"
                       " volatile char* p = new char[n]; p[0] = 1; return 42; }\n",
        "RE": "int f() { volatile int* p = nullptr; *p = 1; return 42; }\n",
        "CE": "int f( { return 42; }\n",
    }),
    "java": (JAVA_DRIVER, {
        "ACC": java_solution("return 42;"),
        "WA": java_solution("return 41;"),
        "TLE": java_solution("while (true) {}"),
        "MLE-cgroup": java_solution("java.util.List<byte[]> l = new java.util.ArrayList<>();"
                                    " for (int i = 0; i < 1000; i++) l.add(new byte[1 << 20]);"
                                    " return l.size() > 0 ? 42 : 0;"),
        "MLE-runtime": java_solution("long[] a = new long[Integer.MAX_VALUE - 8]; return a.length > 0 ? 42 : 0;"),
        "RE": java_solution("throw new RuntimeException(\"boom\");"),
        "CE": java_solution("return 42"),
    }),
    # C has no runtime out-of-memory message (malloc just returns NULL), so no MLE-runtime.
    "c": (C_DRIVER, {
        "ACC": "int f(void) { return 42; }\n",
        "WA": "int f(void) { return 41; }\n",
        "TLE": "int f(void) { volatile long i = 0; for (;;) i++; }\n",
        "MLE-cgroup": "#include <stdlib.h>\n#include <string.h>\n"
                      "int f(void) { char* p = malloc(200 << 20); memset(p, 1, 200 << 20);"
                      " return ((volatile char*)p)[100 << 20] + 41; }\n",
        "RE": "int f(void) { volatile int* p = 0; *p = 1; return 42; }\n",
        "CE": "int f( { return 42; }\n",
    }),
    "go": (GO_DRIVER, {
        "ACC": go_solution("return 42"),
        "WA": go_solution("return 41"),
        "TLE": go_solution("for {\n}"),
        "MLE-cgroup": go_solution("b := make([]byte, 200<<20)\nfor i := range b {\nb[i] = 1\n}\nreturn int(b[100<<20]) + 41"),
        "MLE-runtime": go_solution("b := make([]byte, 1<<40)\nb[0] = 1\nreturn 42"),
        "RE": go_solution('panic("boom")'),
        "CE": go_solution("return 42 +"),
    }),
    # Node's heap is as large as the limit, so the memory watch kills a heap blow-up
    # before V8 reports it: no MLE-runtime.
    "javascript": (JS_DRIVER, {
        "ACC": js_solution("return 42;"),
        "WA": js_solution("return 41;"),
        "TLE": js_solution("for (;;) {}"),
        # Buffers live outside the JavaScript heap, so this is the cgroup's limit, not V8's.
        "MLE-cgroup": js_solution("const a = []; for (let i = 0; i < 200; i++) a.push(Buffer.alloc(1 << 20, 1));"
                                  " return a.length > 0 ? 42 : 0;"),
        "RE": js_solution("throw new Error('boom');"),
        "CE": js_solution("return 42 +;"),
    }),
    "rust": (RUST_DRIVER, {
        "ACC": rust_solution("42"),
        "WA": rust_solution("41"),
        "TLE": rust_solution("loop {\n    std::hint::black_box(0);\n}"),
        "MLE-cgroup": rust_solution("let v = vec![1u8; 200 << 20];\nstd::hint::black_box(&v);\nv[100 << 20] as i32 + 41"),
        "MLE-runtime": rust_solution("let v: Vec<u8> = Vec::with_capacity(1 << 40);\nstd::hint::black_box(&v);\n42"),
        "RE": rust_solution('panic!("boom")'),
        "CE": rust_solution("42 +"),
    }),
}
OOM_MARKERS = {"python": "MemoryError", "cpp": "std::bad_alloc", "java": "java.lang.OutOfMemoryError",
               "go": "runtime: out of memory", "rust": "memory allocation of"}
# Each "RE" solution's reason: its exit code or signal, then the error's name from stderr.
RE_REASONS = {"python": "exit code 1: ValueError", "cpp": "signal SIGSEGV",
              "java": "exit code 1: java.lang.RuntimeException", "c": "signal SIGSEGV",
              "go": "exit code 2: panic", "javascript": "exit code 1: Error", "rust": "exit code 101: panic"}


class Verdicts(unittest.TestCase):
    def verdict(self, response, want):
        self.assertEqual(response["status"], "COMPLETED", response)
        report = response["report"]
        self.assertEqual(set(report), REPORT_FIELDS)        # today's report shape
        self.assertIsInstance(response["compile_ms"], int)  # beside it, for the consumer's metrics (17)
        self.assertEqual(report["status_code"], want, report)
        return report


class TestVerdictMatrix(Verdicts):
    def test_every_verdict_in_every_language(self):
        for language, (driver, solutions) in MATRIX.items():
            for case, solution in solutions.items():
                with self.subTest(language=language, case=case):
                    report = self.verdict(executor.run_job(**job(language, solution, driver)),
                                          case.split("-")[0])
                    stderr = (report["failed_testcase"] or {}).get("stderr") or ""
                    if case == "MLE-runtime":
                        self.assertIn(OOM_MARKERS[language], stderr)
                    if case == "MLE-cgroup" and language in OOM_MARKERS:
                        self.assertNotIn(OOM_MARKERS[language], stderr)
                    if case == "CE":
                        self.assertTrue(report["compile_error"])
                    elif case == "ACC":
                        self.assertIsNone(report["failed_testcase"])
                    else:   # a plain mismatch has no reason, everything else does
                        self.assertEqual(bool(report["failed_testcase"]["reason"]), case != "WA")
                        self.assertIsInstance(report["failed_testcase"]["time_ms"], int)
                    if case == "RE":
                        self.assertEqual(report["failed_testcase"]["reason"], RE_REASONS[language])


class TestRuntimeErrorNames(Verdicts):
    def test_an_uncaught_error_names_itself_in_the_reason(self):
        drivers = {language: driver for language, (driver, _) in MATRIX.items()}
        for language, solution, reason in (
            ("python", "def f():\n    return [][1]\n", "exit code 1: IndexError"),
            # The message ('secret') can hold a hidden test case's data: only the name is taken.
            ("python", "class Boom(Exception):\n    pass\ndef f():\n    raise Boom('secret')\n",
             "exit code 1: solution.Boom"),
            ("python", f"class {'E' * 100}(Exception):\n    pass\ndef f():\n    raise {'E' * 100}()\n",
             "exit code 1: " + ("solution." + "E" * 100)[:80]),
            ("java", java_solution("int[] a = new int[3]; int i = 5; return a[i];"),
             "exit code 1: java.lang.ArrayIndexOutOfBoundsException"),
            ("cpp", "#include <vector>\nint f() { std::vector<int> v; return v.at(5); }\n",
             "signal SIGABRT: std::out_of_range"),
            ("javascript", js_solution("const o = null; return o.x;"), "exit code 1: TypeError"),
            ("javascript", js_solution("require('assert').strictEqual(1, 2); return 42;"),
             "exit code 1: AssertionError"),
            ("go", go_solution("a := []int{1, 2, 3}\ni := 5\nreturn a[i]"),
             "exit code 2: runtime error: index out of range"),
        ):
            with self.subTest(language=language, reason=reason):
                report = self.verdict(executor.run_job(**job(language, solution, drivers[language])), "RE")
                self.assertEqual(report["failed_testcase"]["reason"], reason)

    def test_a_traceback_printed_to_stdout_names_nothing(self):
        report = self.verdict(executor.run_job(**python_job(
            "import sys\ndef f():\n    print('Traceback (most recent call last):\\nFakeError: x')\n"
            "    sys.exit(3)\n")), "RE")
        self.assertEqual(report["failed_testcase"]["reason"], "exit code 3")


# Per language: a recursion with no end, and its reason at a 128 MB budget. The stack's
# memory counts, so at 64 MB some (Python, C++) are Memory Limit Exceeded instead. In C,
# C++ and Rust an overflow is a plain SIGSEGV; the pad keeps the compiler from making a loop of it.
NATIVE_ENDLESS = "int d(int n) { volatile char pad[16]; pad[0] = (char)n; return d(n + 1) + pad[0]; }\n"
ENDLESS_RECURSION = {
    "python": ("def d(n):\n    return d(n + 1) + 1\ndef f():\n    return d(0)\n", "exit code 1: stack limit exceeded"),
    "java": ("public class Solution { static int d(int n) { return d(n + 1) + 1; }"
             " static int f() { return d(0); } }\n", "exit code 1: stack limit exceeded"),
    "javascript": ("function d(n) { return d(n + 1) + 1; }\n" + js_solution("return d(0);"),
                   "exit code 1: stack limit exceeded"),
    "go": ("package main\n\nfunc d(n int) int {\n\treturn d(n+1) + 1\n}\n\nfunc f() int {\n\treturn d(0)\n}\n",
           "exit code 2: stack limit exceeded"),
    "c": (NATIVE_ENDLESS + "int f(void) { return d(0); }\n", "signal SIGSEGV"),
    "cpp": (NATIVE_ENDLESS + "int f() { return d(0); }\n", "signal SIGSEGV"),
    "rust": ("fn d(n: u64) -> u64 {\n    let pad = [n as u8; 16];\n    let r = d(n + 1);\n"
             "    std::hint::black_box(&pad);\n    r + 1\n}\n" + rust_solution("d(0) as i32"), "signal SIGSEGV"),
}


# Per language: a recursive DFS down a path of 100,000 nodes, from an adjacency list.
# Natively ~300 bytes a frame: about 30 MB of stack, far past the usual 8 MB default.
DEEP_DFS = {
    "python": ("def f():\n    n = 100000\n    adj = [[] for _ in range(n)]\n"
               "    for i in range(1, n):\n        adj[i - 1].append(i)\n        adj[i].append(i - 1)\n"
               "    def depth(u, p):\n        best = 0\n        for v in adj[u]:\n"
               "            if v != p:\n                best = max(best, depth(v, u))\n        return best + 1\n"
               "    return 42 if depth(0, -1) == n else 0\n"),
    "java": ("import java.util.*;\npublic class Solution { static List<List<Integer>> adj = new ArrayList<>();\n"
             "  static int depth(int u, int p) { int best = 0;"
             " for (int v : adj.get(u)) if (v != p) best = Math.max(best, depth(v, u)); return best + 1; }\n"
             "  static int f() { int n = 100000; for (int i = 0; i < n; i++) adj.add(new ArrayList<>());\n"
             "    for (int i = 1; i < n; i++) { adj.get(i - 1).add(i); adj.get(i).add(i - 1); }\n"
             "    return depth(0, -1) == n ? 42 : 0; } }\n"),
    "javascript": ("function depth(adj, u, p) { let best = 0;\n"
                   "  for (const v of adj[u]) if (v !== p) best = Math.max(best, depth(adj, v, u)); return best + 1; }\n"
                   + js_solution("const n = 100000, adj = Array.from({ length: n }, () => []);\n"
                                 "for (let i = 1; i < n; i++) { adj[i - 1].push(i); adj[i].push(i - 1); }\n"
                                 "return depth(adj, 0, -1) === n ? 42 : 0;")),
    "go": ("package main\n\nvar adj [][]int\n\nfunc depth(u, p int) int {\n\tbest := 0\n"
           "\tfor _, v := range adj[u] {\n\t\tif v != p {\n\t\t\tbest = max(best, depth(v, u))\n\t\t}\n\t}\n"
           "\treturn best + 1\n}\n\nfunc f() int {\n\tn := 100000\n\tadj = make([][]int, n)\n"
           "\tfor i := 1; i < n; i++ {\n\t\tadj[i-1] = append(adj[i-1], i)\n\t\tadj[i] = append(adj[i], i-1)\n\t}\n"
           "\tif depth(0, -1) == n {\n\t\treturn 42\n\t}\n\treturn 0\n}\n"),
    "c": ("#include <stdlib.h>\nint *head, *next, *to, edges;\n"
          "void add(int u, int v) { to[edges] = v; next[edges] = head[u]; head[u] = edges++; }\n"
          "int depth(int u, int p) { volatile char frame[256]; frame[0] = 0; int best = 0;\n"
          "  for (int e = head[u]; e != -1; e = next[e]) if (to[e] != p) { int d = depth(to[e], u); if (d > best) best = d; }\n"
          "  return best + 1 + frame[0]; }\n"
          "int f(void) { const int n = 100000; head = malloc(n * sizeof *head);"
          " next = malloc(2 * n * sizeof *next); to = malloc(2 * n * sizeof *to);\n"
          "  for (int i = 0; i < n; i++) head[i] = -1;\n"
          "  for (int i = 1; i < n; i++) { add(i - 1, i); add(i, i - 1); }\n"
          "  return depth(0, -1) == n ? 42 : 0; }\n"),
    "cpp": ("#include <vector>\nstd::vector<std::vector<int>> adj;\n"
            "int depth(int u, int p) { volatile char frame[256]; frame[0] = 0; int best = 0;\n"
            "  for (int v : adj[u]) if (v != p) { int d = depth(v, u); if (d > best) best = d; }\n"
            "  return best + 1 + frame[0]; }\n"
            "int f() { const int n = 100000; adj.assign(n, {});\n"
            "  for (int i = 1; i < n; i++) { adj[i - 1].push_back(i); adj[i].push_back(i - 1); }\n"
            "  return depth(0, -1) == n ? 42 : 0; }\n"),
    "rust": ("fn depth(adj: &[Vec<usize>], u: usize, p: usize) -> usize {\n"
             "    let frame = std::hint::black_box([0u8; 256]);\n"
             "    let mut best = 0;\n"
             "    for &v in &adj[u] { if v != p { best = best.max(depth(adj, v, u)); } }\n"
             "    best + 1 + frame[0] as usize\n}\n"
             "pub fn f() -> i32 {\n    let n = 100_000;\n    let mut adj = vec![Vec::new(); n];\n"
             "    for i in 1..n { adj[i - 1].push(i); adj[i].push(i - 1); }\n"
             "    if depth(&adj, 0, usize::MAX) == n { 42 } else { 0 }\n}\n"),
}


class TestStack(Verdicts):
    """One 64 MB stack in every language (ticket 26)."""

    def test_recursive_dfs_of_depth_100000_fits_a_64_mb_budget_in_every_language(self):
        for language, solution in DEEP_DFS.items():
            with self.subTest(language=language):
                self.verdict(executor.run_job(**job(language, solution, MATRIX[language][0],
                                                    time_limit=2000, memory_limit=64)), "ACC")

    def test_endless_recursion_is_a_runtime_error_in_every_language(self):
        for language, (solution, reason) in ENDLESS_RECURSION.items():
            with self.subTest(language=language):
                report = self.verdict(executor.run_job(**job(language, solution, MATRIX[language][0],
                                                             time_limit=2000, memory_limit=128)), "RE")
                self.assertEqual(report["failed_testcase"]["reason"], reason)

    def test_the_error_that_ended_the_program_decides(self):
        for language, solution, reason in (
            # The traceback shows the RecursionError, then the IndexError raised while handling it.
            ("python", "def d(n):\n    return d(n + 1) + 1\ndef f():\n    try:\n        return d(0)\n"
                       "    except RecursionError:\n        return [][1]\n", "exit code 1: IndexError"),
            ("javascript", js_solution("return new Array(-1).length;"), "exit code 1: RangeError"),
        ):
            with self.subTest(language=language):
                report = self.verdict(executor.run_job(**job(language, solution, MATRIX[language][0],
                                                             memory_limit=128)), "RE")
                self.assertEqual(report["failed_testcase"]["reason"], reason)

    def test_a_program_may_raise_its_own_limit_up_to_its_memory(self):
        for language, solution in (
            ("python", "import sys\ndef d(n):\n    return d(n + 1) + 1\n"
                       "def f():\n    sys.setrecursionlimit(10**8)\n    return d(0)\n"),
            # In its own init, which runs after the worker's.
            ("go", 'package main\n\nimport "runtime/debug"\n\nfunc init() {\n\tdebug.SetMaxStack(1 << 30)\n}\n\n'
                   "func d(n int) int {\n\treturn d(n+1) + 1\n}\n\nfunc f() int {\n\treturn d(0)\n}\n"),
            ("java", "public class Solution { static int r; static int d(int n) { return d(n + 1) + 1; }"
                     " static int f() throws Exception { Thread t = new Thread(null, () -> { r = d(0); }, \"deep\", 1L << 30);"
                     " t.start(); t.join(); return r; } }\n"),
        ):
            with self.subTest(language=language):
                report = self.verdict(executor.run_job(**job(language, solution, MATRIX[language][0],
                                                             time_limit=2000, memory_limit=128)), "MLE")
                # The memory watch's kill, not the runtime failing to grow the stack.
                self.assertNotIn(OOM_MARKERS[language], report["failed_testcase"]["stderr"] or "")


class TestCpp(Verdicts):
    def test_the_largest_jail_fits_under_the_containers_memory_ceiling(self):
        # CALIBRATE's 1024 MB is the most memory any jail gets. The harness runs the executor
        # container under production's --memory ceiling (deploy/run-executor.sh), which must
        # leave it room: past the ceiling Docker kills the whole executor container, and the
        # job never answers.
        hog = "#include <cstring>\nint f() { for (;;) memset(new char[1 << 24], 1, 1 << 24); }\n"
        self.verdict(executor.run_job(**job("cpp", hog, CPP_DRIVER, task="CALIBRATE", time_limit=5000)), "MLE")

    def test_driver_including_the_solution_links_without_duplicate_symbols(self):
        # Compiling solution.cpp on its own as well would define f and counter twice.
        solution = "int counter = 41;\nint f() { return counter + 1; }\n"
        self.verdict(executor.run_job(**job("cpp", solution, CPP_DRIVER)), "ACC")

    def test_cpp20_features_compile(self):
        solution = ("#include <concepts>\n#include <ranges>\n#include <vector>\n"
                    "template <std::integral T> T twice(T x) { return 2 * x; }\n"
                    "int f() { std::vector<int> v{-1, 20, 1}; int s = 0;\n"
                    "  for (int x : v | std::views::filter([](int x) { return x > 0; })) s += twice(x);\n"
                    "  return s; }\n")
        self.verdict(executor.run_job(**job("cpp", solution, CPP_DRIVER)), "ACC")

    def test_segfault_names_the_signal(self):
        report = self.verdict(executor.run_job(**job("cpp", MATRIX["cpp"][1]["RE"], CPP_DRIVER)), "RE")
        self.assertIn("SIGSEGV", report["runtime_error"])
        self.assertEqual(report["failed_testcase"]["reason"], "signal SIGSEGV")

    def test_forbidden_syscall_is_a_runtime_error(self):
        solution = "#include <sched.h>\nint f() { unshare(0); return 42; }\n"
        report = self.verdict(executor.run_job(**job("cpp", solution, CPP_DRIVER)), "RE")
        self.assertIn("forbidden syscall", report["runtime_error"])
        self.assertEqual(report["failed_testcase"]["reason"], "forbidden syscall")

    def test_finishing_over_the_limit_before_the_watchdog_sees_it_is_time_limit_exceeded(self):
        # Each reading answered 0.8 s late: the ~40 ms loop has written its answer and
        # exited before the watchdog's first reading, so only the final one judges it.
        # A slow box that lets the watchdog kill it first fails on the marker.
        driver = CPP_DRIVER.replace("return out.fail();", 'std::puts("exited on its own"); return out.fail();')
        with executor.slow_clock(0.8):
            report = self.verdict(executor.run_job(**job("cpp", cpp_loop(50_000_000), "#include <cstdio>\n" + driver,
                                                         time_limit=1)), "TLE")
        outcome = report["failed_testcase"]
        self.assertEqual(outcome["reason"], "cpu time limit exceeded")
        self.assertIn("exited on its own", outcome["std_output"])
        self.assertGreater(outcome["time_ms"], 1)

    def test_a_signal_after_the_limit_is_still_time_limit_exceeded(self):
        # As above, but the program then dies by a signal: the judged time decides, not
        # the signal (as when nsjail's rlimit_cpu ends a run with SIGKILL).
        driver = CPP_DRIVER.replace("return out.fail();", "out.close(); std::abort();")
        with executor.slow_clock(0.8):
            report = self.verdict(executor.run_job(**job("cpp", cpp_loop(50_000_000), "#include <cstdlib>\n" + driver,
                                                         time_limit=1)), "TLE")
        self.assertEqual(report["failed_testcase"]["reason"], "cpu time limit exceeded")


class TestJava(Verdicts):
    def test_64_mb_of_arrays_fits_a_128_mb_budget(self):
        solution = java_solution("int[][] a = new int[64][];"
                                 " for (int i = 0; i < 64; i++) a[i] = new int[262144]; return 42;")
        self.verdict(executor.run_job(**job("java", solution, JAVA_DRIVER, time_limit=5000,
                                            memory_limit=128)), "ACC")

    def test_cpu_time_of_a_single_threaded_workload_is_not_inflated(self):
        # Allocation-heavy, so a parallel collector would burn CPU on other cores.
        # The driver prints the JVM's uptime (its wall time) as debug output.
        solution = java_solution(
            "long end = System.nanoTime() + 1_500_000_000L, s = 0;"
            " while (System.nanoTime() < end) { java.util.List<Integer> l = new java.util.ArrayList<>();"
            " for (int i = 0; i < 10000; i++) l.add(i); s += l.size(); }"
            " return s > 0 ? 42 : 0;")
        driver = ("public class Main { public static void main(String[] a) throws Exception { int r = Solution.f();"
                  " System.out.println(\"uptime_ms \" + java.lang.management.ManagementFactory"
                  ".getRuntimeMXBean().getUptime()); " + JAVA_WRITE + " } }\n")
        report = self.verdict(executor.run_job(**job("java", solution, driver, task="RUN_CODE",
                                                     time_limit=5000, memory_limit=128)), "ACC")
        uptime_ms = int(report["test_results"][0]["std_output"].split()[-1])
        self.assertGreaterEqual(uptime_ms, 1500)
        self.assertLessEqual(report["runtime_ms"], uptime_ms + JAIL_CPU_OVERHEAD_MS, report["runtime_ms"])


class TestSandboxOverhead(Verdicts):
    def test_a_trivial_program_reports_less_than_an_empty_jail_costs(self):
        overhead = executor.ready()["overhead"]
        self.assertGreater(overhead["memory_kb"], 1024, overhead)   # nsjail's own footprint
        report = self.verdict(executor.run_job(**job("c", "int f(void) { return 42; }\n", C_DRIVER)), "ACC")
        self.assertLessEqual(report["memory_mb"], 2, report)   # a static binary's few pages
        self.assertLess(report["memory_mb"] * 1024, overhead["memory_kb"], (report, overhead))
        self.assertLess(report["runtime_ms"], max(overhead["time_ms"], 20), (report, overhead))


class TestC(Verdicts):
    def test_driver_including_the_solution_links_with_libm(self):
        # Compiling solution.c on its own as well would define f and counter twice.
        solution = "#include <math.h>\nint counter = 41;\nint f(void) { volatile double x = 2; return counter + (int)sqrt(x * 0.5); }\n"
        self.verdict(executor.run_job(**job("c", solution, C_DRIVER)), "ACC")


class TestGo(Verdicts):
    def test_a_job_compiles_well_under_the_compile_time_limit(self):
        # Prebuilt standard library: compile and link take about a second, not the
        # ~10 s a cold `go build` spends rebuilding the standard library.
        solution = ('package main\n\nimport (\n"sort"\n"strings"\n)\n\n'
                    'func f() int {\ns := strings.Fields("3 1 2")\nsort.Strings(s)\nreturn len(s) * 14\n}\n')
        started = time.monotonic()
        self.verdict(executor.run_job(**job("go", solution, GO_DRIVER)), "ACC")
        self.assertLess(time.monotonic() - started, 5)   # the compile limit is 30 s

    def test_runtime_error_is_the_panics_exit_code(self):
        report = self.verdict(executor.run_job(**job("go", MATRIX["go"][1]["RE"], GO_DRIVER)), "RE")
        self.assertIn("exit code 2", report["runtime_error"])
        self.assertIn("panic: boom", report["runtime_error"])
        self.assertEqual(report["failed_testcase"]["reason"], "exit code 2: panic")


class TestJavaScript(Verdicts):
    def test_syntax_error_is_a_compile_error_with_nodes_message(self):
        report = self.verdict(executor.run_job(**job("javascript", MATRIX["javascript"][1]["CE"], JS_DRIVER)), "CE")
        self.assertIn("solution.js", report["compile_error"])
        self.assertIn("SyntaxError", report["compile_error"])

    def test_syntax_error_in_the_driver_is_a_compile_error_too(self):
        report = self.verdict(executor.run_job(**job("javascript", MATRIX["javascript"][1]["ACC"],
                                                     "const { f } = require('./solution');\nconsole.log(f(;\n")), "CE")
        self.assertIn("main.js", report["compile_error"])

    def test_heap_blow_up_is_memory_limit_exceeded(self):
        self.verdict(executor.run_job(**job("javascript", js_solution("const a = []; for (;;) a.push({ i: a.length });"),
                                            JS_DRIVER, time_limit=5000, memory_limit=128)), "MLE")

    def test_calibrations_memory_limit_starts_node(self):
        # CALIBRATE's 1024 MB is the largest heap Node gets, so the most address space (rlimit_as).
        report = self.verdict(executor.run_job(**job("javascript", MATRIX["javascript"][1]["ACC"], JS_DRIVER,
                                                     task="CALIBRATE")), "ACC")
        self.assertTrue(report["calibration"])

    def test_64_mb_of_objects_fits_a_128_mb_budget(self):
        solution = js_solution("const a = []; for (let i = 0; i < 64; i++) a.push(new Array(1 << 17).fill(i));"
                               " return a.length === 64 ? 42 : 0;")
        self.verdict(executor.run_job(**job("javascript", solution, JS_DRIVER, time_limit=5000,
                                            memory_limit=128)), "ACC")


class TestRust(Verdicts):
    def test_a_compile_past_768_mb_is_a_compile_error(self):
        # Constant evaluation builds the 1 GiB array in rustc's own memory.
        solution = "static A: [u8; 1 << 30] = [1; 1 << 30];\npub fn f() -> i32 {\n    A[7] as i32 + 41\n}\n"
        report = self.verdict(executor.run_job(**job("rust", solution, RUST_DRIVER)), "CE")
        self.assertIn("exceeded its memory limit", report["compile_error"])

    def test_runtime_error_is_the_panics_exit_code(self):
        report = self.verdict(executor.run_job(**job("rust", MATRIX["rust"][1]["RE"], RUST_DRIVER)), "RE")
        self.assertIn("exit code 101", report["runtime_error"])
        self.assertIn("boom", report["runtime_error"])
        self.assertEqual(report["failed_testcase"]["reason"], "exit code 101: panic")


class TestPythonVerdicts(Verdicts):
    def test_syntax_error_is_a_compile_error_with_the_interpreters_message(self):
        report = self.verdict(executor.run_job(**python_job("def f(:\n    return 42\n")), "CE")
        self.assertIn("solution.py", report["compile_error"])
        self.assertIn("SyntaxError", report["compile_error"])

    def test_memory_marker_after_a_lot_of_stderr_is_still_memory_limit_exceeded(self):
        # stderr keeps its tail, where the marker is.
        self.verdict(executor.run_job(**python_job(
            "import sys\ndef f():\n    sys.stderr.write('e' * 300000 + '\\n')\n    x = 'x' * (10**12)\n"
            "    return 42\n")), "MLE")

    def test_time_limit_keeps_partial_output(self):
        report = self.verdict(executor.run_job(**python_job(
            "def f():\n    print('debug marker 123')\n    while True: pass\n")), "TLE")
        self.assertIn("debug marker 123", report["failed_testcase"]["std_output"])

    def test_submit_accepted(self):
        accepted = python_job(ADD, ADD_DRIVER, test_cases=CASES)
        report = self.verdict(executor.run_job(**accepted), "ACC")
        self.assertEqual((report["total_correct"], report["total_testcases"]), (2, 2))
        self.assertEqual(reruns(accepted), 0)     # well under its limit: each test case runs once

    def test_run_code_reports_every_test_case(self):
        cases = [CASES[0], {"input": "1 1", "expectedOutput": "3"}]
        report = self.verdict(executor.run_job(**python_job(ADD, ADD_DRIVER, task="RUN_CODE",
                                                            test_cases=cases)), "WA")
        self.assertEqual([t["status"] for t in report["test_results"]], ["PASSED", "FAILED"])
        self.assertEqual(report["test_results"][1]["actual_output"], "2\n")   # as the driver wrote it
        self.assertIsNone(report["test_results"][0]["reason"])
        self.assertIsNone(report["test_results"][1]["reason"])
        for outcome in report["test_results"]:
            self.assertIsInstance(outcome["time_ms"], int)
            self.assertNotIn("cpu_ms", outcome)     # replaced by the judged time

    def test_wrong_answer_stops_submit(self):
        report = self.verdict(executor.run_job(**python_job(
            "def add(a,b):\n    return a-b\n", ADD_DRIVER, test_cases=CASES)), "WA")
        self.assertEqual(report["failed_testcase"]["index"], 0)

    def test_exit_255_is_runtime_error(self):
        report = self.verdict(executor.run_job(**python_job(
            "import sys\ndef f():\n    sys.exit(255)\n")), "RE")
        self.assertIn("exit code 255", report["runtime_error"])
        self.assertEqual(report["failed_testcase"]["reason"], "exit code 255")

    def test_exit_139_is_an_exit_code_not_a_signal(self):
        report = self.verdict(executor.run_job(**python_job(
            "import sys\ndef f():\n    sys.exit(139)\n")), "RE")
        self.assertIn("exit code 139", report["runtime_error"])
        self.assertEqual(report["failed_testcase"]["reason"], "exit code 139")

    def test_forbidden_syscall_is_a_runtime_error(self):
        report = self.verdict(executor.run_job(**python_job(
            "import ctypes\ndef f():\n    ctypes.CDLL(None).syscall(165)\n    return 42\n")), "RE")   # mount
        self.assertIn("forbidden syscall", report["runtime_error"])

    def test_cpu_loop_is_time_limit_exceeded(self):
        self.verdict(executor.run_job(**python_job("def f():\n    while True: pass\n")), "TLE")

    def test_cpu_spin_is_killed_within_100_ms_of_the_end_of_the_overshoot_and_runs_once(self):
        # 200 ms budget x Python's 3 = 600 ms enforced, and its overshoot 60 ms (10%).
        # No driver timing: runtime is the judged time.
        spin = python_job("def f():\n    while True: pass\n", time_limit=200)
        report = self.verdict(executor.run_job(**spin), "TLE")
        outcome = report["failed_testcase"]
        self.assertEqual(outcome["reason"], "cpu time limit exceeded")
        self.assertNotIn("error_message", outcome)
        self.assertGreater(outcome["time_ms"], 660, outcome["time_ms"])
        self.assertLessEqual(outcome["time_ms"], 760, outcome["time_ms"])
        self.assertEqual(report["runtime_ms"], outcome["time_ms"])
        self.assertEqual(reruns(spin), 0)

    def test_sleeping_is_a_wall_time_limit_and_runs_once(self):
        # 333 ms x 3 = 999 ms enforced; wall is killed at 2 x 999 + 1000 ms. The
        # overshoot is on the judged time only, and sleeping uses almost none of it.
        sleep = python_job("import time\ndef f():\n    time.sleep(30)\n", time_limit=333)
        started = time.monotonic()
        report = self.verdict(executor.run_job(**sleep), "TLE")
        self.assertLess(time.monotonic() - started, 4)
        self.assertEqual(report["failed_testcase"]["reason"], "wall time limit exceeded")
        self.assertEqual(reruns(sleep), 0)

    def test_finishing_just_under_the_enforced_limit_is_accepted(self):
        # 500 ms x 3 = 1500 ms enforced; leave room for interpreter startup. The loop
        # watches the wall clock: on an idle core the judged time follows it (~0.9x).
        self.verdict(executor.run_job(**python_job(
            "import time\ndef f():\n    t = time.perf_counter()\n"
            "    while time.perf_counter() - t < 1.2: pass\n    return 42\n",
            time_limit=500)), "ACC")

    def test_runtime_is_the_drivers_own_timing_when_it_emits_one(self):
        driver = F_DRIVER + "open('/stats/stats.txt', 'a').write('driver_ns 7000000\\n')\n"
        report = self.verdict(executor.run_job(**python_job("def f():\n    return 42\n", driver)), "ACC")
        self.assertEqual(report["runtime_ms"], 7)

    def test_runtime_without_driver_timing_is_the_judged_time_not_wall_time(self):
        report = self.verdict(executor.run_job(**python_job(
            "import time\ndef f():\n    time.sleep(2)\n    return 42\n", task="RUN_CODE")), "ACC")
        outcome = report["test_results"][0]
        self.assertEqual(outcome["runtime_ms"], outcome["time_ms"])
        self.assertLess(outcome["runtime_ms"], 1000)   # startup only; the 2 s sleep isn't counted

    def test_allocating_past_the_limit_is_memory_limit_exceeded(self):
        self.verdict(executor.run_job(**python_job(
            "def f():\n    x = ' ' * (200 * 1024 * 1024)\n    return 42 if x else 0\n",
            memory_limit=128, time_limit=5000)), "MLE")

    def test_stdout_flood_is_output_limit_exceeded_quickly(self):
        started = time.monotonic()
        self.verdict(executor.run_job(**python_job(
            "def f():\n    while True: print('x' * 65536)\n")), "OLE")
        self.assertLess(time.monotonic() - started, 3)   # cut at the cap, not at the time limit

    def test_stdout_just_under_the_cap_is_judged(self):
        self.verdict(executor.run_job(**python_job(
            f"def f():\n    print('x' * {OUTPUT_CAP - 100})\n    return 42\n", time_limit=2000)), "ACC")

    def test_stderr_is_capped_but_not_fatal(self):
        report = self.verdict(executor.run_job(**python_job(
            "import sys\ndef f():\n    for _ in range(64): sys.stderr.write('e' * 65536)\n    sys.exit(3)\n",
            time_limit=2000)), "RE")
        self.assertIn("exit code 3", report["runtime_error"])
        self.assertLessEqual(len(report["failed_testcase"]["stderr"]), OUTPUT_CAP)

    def test_stderr_flood_is_output_limit_exceeded(self):
        self.verdict(executor.run_job(**python_job(
            "import sys\ndef f():\n    while True: sys.stderr.write('e' * 65536)\n")), "OLE")


def in_executor(script) -> str:
    """Run a Python script in the executor's container, beside the executor; its stdout."""
    return subprocess.run(["docker", "exec", executor.container, "python3", "-c", script],
                          check=True, capture_output=True, text=True, timeout=120).stdout


# SIGSTOP the first run-phase nsjail to start. nsjail is not PID 1, so the signal works.
STOP_RUN_NSJAIL = r'''
import os, signal, time
deadline = time.monotonic() + 60
while time.monotonic() < deadline:
    for pid in filter(str.isdigit, os.listdir("/proc")):
        try:
            with open(f"/proc/{pid}/cmdline", "rb") as f:
                argv = f.read().split(b"\0")
        except OSError:
            continue
        if argv[0].endswith(b"nsjail") and b"/opt/executor/sandbox/run.cfg" in argv:
            os.kill(int(pid), signal.SIGSTOP)
            raise SystemExit(0)
    time.sleep(0.01)
raise SystemExit("no run-phase nsjail started")
'''

# Every process but init (PID 1), the executor and what docker exec started (parent 0).
LIST_JAIL_PROCESSES = r'''
import os
for pid in filter(str.isdigit, os.listdir("/proc")):
    try:
        with open(f"/proc/{pid}/stat") as f:
            state, ppid = f.read().rsplit(")", 1)[1].split()[:2]
        with open(f"/proc/{pid}/cmdline", "rb") as f:
            cmdline = f.read().replace(b"\0", b" ").decode(errors="replace")
    except OSError:
        continue
    if pid != "1" and ppid != "0" and cmdline != "python3 -u executor.py ":
        print(pid, state, cmdline)
'''


class TestHungNsjail(Verdicts):
    def test_a_hung_nsjail_is_killed_with_its_jail_and_the_slot_judges_the_next_job(self):
        stopper = subprocess.Popen(["docker", "exec", executor.container, "python3", "-c", STOP_RUN_NSJAIL])
        # 333 ms x 3 = 999 ms enforced. The watchdog kills the sleep at the wall limit (3 s), but
        # the stopped nsjail never reaps it: the outer timeout, 10 s above nsjail's 4 s, ends the run.
        started = time.monotonic()
        response = executor.run_job(**python_job("import time\ndef f():\n    time.sleep(60)\n", time_limit=333))
        self.assertEqual(stopper.wait(10), 0)
        self.assertEqual(response["status"], "FAILED", response)
        self.assertIn("nsjail hung past the 14 s outer timeout", response["error"])
        self.assertLess(time.monotonic() - started, 30)
        self.assertEqual(in_executor(LIST_JAIL_PROCESSES), "")
        self.verdict(executor.run_job(**python_job("def f():\n    return 42\n")), "ACC")
    # Untested: nsjail still alive 5 s after the outer timeout's SIGKILL raises, a worker failure.
    # Nothing from outside can make a process survive SIGKILL.


# nsjail with the run profile, alone: no executor, no watchdog, the probe as the program.
NSJAIL = ["nsjail", "--config", "/opt/executor/sandbox/run.cfg", "--user", "1000:61001:1", "--group", "1000:61001:1",
          "--bindmount_ro", "/usr/local/bin/probe", "--env", "GOMAXPROCS=1", "--bindmount_ro", "/tmp:/code"]


def nsjail_log(*flags, probe):
    """Run `probe` under nsjail's run profile with `flags`, in the executor's container; nsjail's log."""
    return subprocess.run(["docker", "exec", executor.container, *NSJAIL, *flags, "--", "/usr/local/bin/probe", probe],
                          capture_output=True, text=True, timeout=60).stderr


class TestNsjailBackstops(unittest.TestCase):
    """
    nsjail's own limits, run directly: through every public seam the watchdog acts
    first (the spec's one exception to testing only through seams). Each checks
    what the classification reads in nsjail's log.
    """

    def test_rlimit_cpu_ends_a_spin_with_sigkill_and_no_time_limit_line(self):
        # SIGKILL, not SIGXCPU: nsjail sets the soft and hard limits alike. Only the
        # judged time can tell this from a program's own SIGKILL.
        log = nsjail_log("--rlimit_cpu", "1", "--time_limit", "30", probe="spin")
        self.assertIn("terminated with signal: SIGKILL (9)", log)
        self.assertNotIn("time limit", log.lower())

    def test_time_limit_ends_a_sleep_with_a_time_limit_line(self):
        log = nsjail_log("--rlimit_cpu", "30", "--time_limit", "1", probe="sleep")
        self.assertIn("run time >= time limit", log)     # the classification reads "time limit"
        self.assertIn("terminated with signal: SIGKILL (9)", log)


# Drivers whose answer is their input, with debug output printed around it.
ECHO_DRIVERS = {
    "python": ("import sys\nprint(41)\ndata = sys.stdin.buffer.read()\n"
               "with open('/stats/answer.txt', 'wb') as out:\n    out.write(data)\nprint(41)\n"),
    "c": ("#include <stdio.h>\nint main(void) {\n  static char buf[1 << 16];\n  size_t n;\n  printf(\"41\\n\");\n"
          "  FILE *out = fopen(\"/stats/answer.txt\", \"wb\");\n  if (!out) return 1;\n"
          "  while ((n = fread(buf, 1, sizeof buf, stdin)) > 0) fwrite(buf, 1, n, out);\n"
          "  if (fclose(out) != 0) return 1;\n  printf(\"41\\n\");\n  return 0;\n}\n"),
}


def echo(language, answer, expected, checker=None, task="SUBMIT_CODE"):
    extra = {} if checker is None else {"checker": checker}
    return executor.run_job(**job(language, "", ECHO_DRIVERS[language], task=task, test_cases=[
        {"input": answer, "expectedOutput": expected}], **extra))


class TestCheckers(Verdicts):
    def check(self, answer, expected, want, checker=None):
        for language in ECHO_DRIVERS:
            with self.subTest(language=language, answer=answer, expected=expected, checker=checker):
                self.verdict(echo(language, answer, expected, checker), want)

    def test_without_a_checker_the_answer_must_match_line_by_line(self):
        self.check("1 2  \n", "1 2", "ACC")                 # trailing spaces are ignored
        self.check("  1 2", "1 2", "WA")                    # leading spaces count
        self.check("1 2", "  1 2", "WA")
        self.check("  1 2\n3", "  1 2\n3", "ACC")         # so an indented first line can match
        self.check("1  2", "1 2", "WA")
        self.check("0.30000000000000004", "0.3", "WA")
        self.check("1\n  2 \n\n\n", "1\n  2", "ACC")       # so are trailing blank lines
        self.check("1\n\n2", "1\n2", "WA")                  # a blank line in the middle counts
        self.check("1\n2", "1\n 2", "WA")
        self.check("1 2", "1\n2", "WA")

    def test_exact_mode_is_the_default(self):
        self.check("1  2", "1 2", "WA", {"mode": "exact"})
        self.check("1\n2\n", "1\n2", "ACC", {"mode": "exact"})

    def test_line_endings_do_not_matter_in_any_mode(self):
        for checker in (None, {"mode": "tokens"}, {"mode": "float"}):
            self.check("1\r\n2\r\n", "1\n2", "ACC", checker)
            self.check("1\n2\n", "1\r\n2", "ACC", checker)    # an expected output saved on Windows
            self.check("1\r2", "1\n2", "ACC", checker)
        self.check("1\r\n\r\n2", "1\n2", "WA")

    def test_the_answer_is_reported_as_written_and_everything_printed_as_debug_output(self):
        for language in ECHO_DRIVERS:
            with self.subTest(language=language):
                report = self.verdict(echo(language, "1\r\n2\r\n", "1\n2", task="RUN_CODE"), "ACC")
                outcome = report["test_results"][0]
                self.assertEqual(outcome["actual_output"], "1\r\n2\r\n")
                self.assertEqual(outcome["std_output"], "41\n41\n")

    def test_tokens_ignores_whitespace_and_line_breaks_between_tokens(self):
        self.check("1 \t 2", "1 2", "ACC", {"mode": "tokens"})
        self.check("1 2\n3", "1\n2 3", "ACC", {"mode": "tokens"})
        self.check("1 2 3", "1 2", "WA", {"mode": "tokens"})
        self.check("1 2\n3", "1 3\n2", "WA", {"mode": "tokens"})

    def test_float_accepts_within_the_default_epsilon(self):
        self.check("0.30000000000000004", "0.3", "ACC", {"mode": "float"})
        self.check("yes 1.0000001", "yes 1", "ACC", {"mode": "float"})
        self.check("0.30000000000000004\n1", "0.3 1.0000001", "ACC", {"mode": "float"})

    def test_float_rejects_outside_the_epsilon(self):
        self.check("0.3001", "0.3", "WA", {"mode": "float"})
        self.check("no 0.3", "yes 0.3", "WA", {"mode": "float"})
        self.check("nan", "nan", "ACC", {"mode": "float", "absEpsilon": 1})   # same token
        self.check("0.31", "0.3", "WA", {"mode": "float", "absEpsilon": 0.001, "relEpsilon": 0})
        self.check("0.3\n0.31", "0.3\n0.3", "WA", {"mode": "float"})

    def test_float_epsilons_widen_the_tolerance(self):
        self.check("0.31", "0.3", "ACC", {"mode": "float", "absEpsilon": 0.02})
        self.check("1050", "1000", "ACC", {"mode": "float", "relEpsilon": 0.1})

    def test_unknown_mode_is_a_worker_failure_naming_it(self):
        response = echo("python", "1", "1", {"mode": "lines"})
        self.assertEqual(response["status"], "FAILED", response)
        self.assertIn("lines", response["error"])

    def test_a_negative_epsilon_is_a_worker_failure(self):
        response = echo("python", "1", "1", {"mode": "float", "absEpsilon": -1})
        self.assertEqual(response["status"], "FAILED", response)
        self.assertIn("absEpsilon", response["error"])


ANSWER_CAP = 256 * 1024     # apart from OUTPUT_CAP


def answer_driver(language, answer, then=None):
    """
    A driver (no user code) that prints 41, writes `answer` ({language: code}) to the
    answer file, then runs `then` ({language: code}, optional).
    """
    if language == "python":
        return (f"print(41)\nwith open('/stats/answer.txt', 'wb') as out:\n    out.write({answer['python']})\n"
                f"{(then or {}).get('python', '')}\n")
    return ("#include <stdio.h>\n#include <stdlib.h>\nint main(void) {\n  printf(\"41\\n\");\n"
            "  FILE *out = fopen(\"/stats/answer.txt\", \"wb\");\n  if (!out) return 1;\n"
            f"  {answer['c']}\n  if (fclose(out) != 0) return 1;\n  fflush(stdout);\n"
            f"  {(then or {}).get('c', '')}\n  return 0;\n}}\n")


PRINT_NEAR_CAP = {"python": f"print('y' * {OUTPUT_CAP - 100})",
                  "c": f'for (int i = 0; i < {OUTPUT_CAP - 100}; i++) putchar(\'y\');'}
ANSWER_42 = {"python": "b'42\\n'", "c": 'fputs("42\\n", out);'}
INVALID_UTF8 = {"python": "b'4\\xff2\\n'", "c": 'fputs("4\\xff" "2\\n", out);'}


def x_bytes(n):
    return {"python": f"b'x' * {n}", "c": f"for (long i = 0; i < {n}; i++) fputc('x', out);"}


class TestAnswerFile(Verdicts):
    LANGUAGES = ("python", "c")

    def outcome(self, language, driver, user_code="", want="ACC", expected="42", **kw):
        report = self.verdict(executor.run_job(**job(language, user_code, driver, task="RUN_CODE",
                                                     test_cases=[{"input": "", "expectedOutput": expected}],
                                                     **kw)), want)
        return report["test_results"][0]

    def test_debug_output_never_changes_the_verdict(self):
        for language in self.LANGUAGES:
            with self.subTest(language=language):
                outcome = self.outcome(language, answer_driver(language, ANSWER_42))
                self.assertEqual((outcome["actual_output"], outcome["std_output"]), ("42\n", "41\n"))
                # Printing the expected output doesn't make a wrong answer right.
                outcome = self.outcome(language, answer_driver(language, ANSWER_42), want="WA", expected="41")
                self.assertIsNone(outcome["reason"])           # a plain mismatch has no reason

    def test_a_clean_exit_without_an_answer_is_wrong_answer(self):
        exits = {"python": ("import sys\ndef f():\n    print(42)\n    sys.exit(0)\n", F_DRIVER),
                 "c": ('#include <stdio.h>\n#include <stdlib.h>\nint f(void) { printf("42\\n"); exit(0); }\n',
                       C_DRIVER)}
        for language, (user_code, driver) in exits.items():
            with self.subTest(language=language):
                outcome = self.outcome(language, driver, user_code, want="WA")
                self.assertEqual(outcome["reason"], "no answer written")
                self.assertEqual((outcome["actual_output"], outcome["std_output"]), ("", "42\n"))
                # A test case without an expected output still needs an answer.
                outcome = self.outcome(language, driver, user_code, want="WA", expected="")
                self.assertEqual(outcome["reason"], "no answer written")

    def test_without_an_expected_output_any_answer_passes(self):
        for language in self.LANGUAGES:
            with self.subTest(language=language):
                outcome = self.outcome(language, answer_driver(language, ANSWER_42), expected="")
                self.assertEqual(outcome["actual_output"], "42\n")

    def test_an_answer_over_its_cap_is_output_limit_exceeded(self):
        for language in self.LANGUAGES:
            with self.subTest(language=language):
                outcome = self.outcome(language, answer_driver(language, x_bytes(ANSWER_CAP + 1)), want="OLE")
                self.assertEqual(outcome["reason"], "answer limit exceeded")
                # Printed output has its own cap: both full at once is still judged.
                outcome = self.outcome(language, answer_driver(language, x_bytes(ANSWER_CAP), PRINT_NEAR_CAP), want="WA")
                self.assertEqual(len(outcome["actual_output"]), ANSWER_CAP)
                self.assertGreater(len(outcome["std_output"]), OUTPUT_CAP - 200)

    def test_crashes_and_limits_come_before_the_answer(self):
        then = {
            ("RE", "exit code 3"): {"python": "raise SystemExit(3)", "c": "return 3;"},
            ("TLE", "cpu time limit exceeded"): {"python": "while True: pass",
                                                 "c": "for (volatile long i = 0;; i++);"},
            ("RE", "signal SIGSEGV"): {"python": "import ctypes\nctypes.string_at(0)",
                                       "c": "*(volatile int *)0 = 1;"},
            ("MLE", "memory limit exceeded"): {"python": "x = ' ' * (200 << 20)",
                                               "c": "{ volatile char *p = malloc(200 << 20);"
                                                    " for (long i = 0; i < 200 << 20; i += 4096) p[i] = 1; }"},
            ("OLE", "output limit exceeded"): {"python": "while True: print('x' * 65536)",
                                               "c": 'for (;;) printf("%065536d\\n", 0);'},
        }
        for (want, reason), code in then.items():
            for language in self.LANGUAGES:
                with self.subTest(language=language, want=want):
                    outcome = self.outcome(language, answer_driver(language, ANSWER_42, code), want=want)
                    self.assertEqual(outcome["reason"], reason)

    def test_invalid_utf8_in_the_answer_is_replaced(self):
        for language in self.LANGUAGES:
            with self.subTest(language=language):
                outcome = self.outcome(language, answer_driver(language, INVALID_UTF8), want="WA")
                self.assertEqual(outcome["actual_output"], "4�2\n")


CALIBRATE_RUNS = 5          # CALIBRATION_RUNS default
# The first line each toolchain's version command prints, as pinned in the image.
TOOLCHAIN_VERSIONS = {"python": "Python 3.12.", "cpp": "g++-13 (Ubuntu 13.", "c": "gcc-13 (Ubuntu 13.",
                      "java": 'openjdk version "21.', "go": "compile version go1.24.13",
                      "javascript": "v22.23.5", "rust": "rustc 1.100.0"}
# Each language's memory baseline (an empty program's footprint is confirmed under it);
# C, C++ and Rust have none, but a static binary still touches a few pages.
MEMORY_BASELINES = {"python": 16, "cpp": 2, "java": 192, "c": 2, "go": 8, "javascript": 128, "rust": 2}
NICE_TIME_LIMITS = (500, 1000, 1500, 2000, 3000, 5000, 8000, 10000, 15000, 20000, 30000)
# About a second natively on the dev box (2026-11-26), whose speed has varied 3x across weeks.
ONE_SECOND_LOOP = cpp_loop(1_500_000_000)


def calibrate(language, user_code, driver, **kw):
    return job(language, user_code, driver, task="CALIBRATE", **kw)


class TestCalibrate(Verdicts):
    def recommendation(self, response):
        calibration = self.verdict(response, "ACC")["calibration"]
        for case in calibration["testcases"]:
            self.assertTrue(case["verified"], case)
            self.assertEqual(len(case["samples"]), CALIBRATE_RUNS, case)
            for sample in case["samples"]:
                self.assertTrue({"time_ms", "wall_ms"} <= set(sample), sample)
                self.assertNotIn("cpu_ms", sample)      # gVisor's count: decides nothing
                self.assertNotIn("runtime_ms", sample)  # only ever repeated driver_ms or time_ms
        return calibration["recommendation"]

    def test_every_language_recommends_limits_and_names_its_toolchain(self):
        for language, (driver, solutions) in MATRIX.items():
            with self.subTest(language=language):
                response = executor.run_job(**calibrate(language, solutions["ACC"], driver))
                rec = self.recommendation(response)
                self.assertGreaterEqual(rec["time_limit_ms"], 500, rec)      # the time floor
                self.assertGreaterEqual(rec["memory_limit_mb"], 64, rec)     # the memory floor
                # The recommendation is a budget: the reference's own share, in C++ terms,
                # in judged time.
                self.assertGreaterEqual(rec["time_limit_ms"] * rec["time_multiplier"],
                                        3 * rec["reference_time_ms"], rec)
                self.assertGreaterEqual(rec["memory_limit_mb"],
                                        2 * (rec["reference_memory_mb"] - rec["memory_baseline_mb"]), rec)
                self.assertIn(rec["time_limit_ms"], NICE_TIME_LIMITS, rec)
                self.assertLessEqual(rec["reference_memory_mb"], MEMORY_BASELINES[language], rec)
                self.assertIsNone(rec["gap_verified"], rec)
                version = response["report"]["calibration"]["environment"]["runtime_version"]
                self.assertTrue(version.startswith(TOOLCHAIN_VERSIONS[language]), version)
                # A problem stored with that budget judges its own reference Accepted.
                self.verdict(executor.run_job(**job(language, solutions["ACC"], driver,
                                                    time_limit=rec["time_limit_ms"],
                                                    memory_limit=rec["memory_limit_mb"])), "ACC")

    def test_slow_and_hog_code_pass_the_gap_checks(self):
        # Python, and the two languages whose runtime baselines dwarf a small budget.
        for language in ("python", "java", "javascript"):
            driver, solutions = MATRIX[language]
            with self.subTest(language=language):
                rec = self.recommendation(executor.run_job(**calibrate(
                    language, solutions["ACC"], driver, slow_code=solutions["TLE"],
                    hog_code=solutions["MLE-cgroup"])))
                self.assertEqual(rec["gap_verified"], "both", rec)
                self.assertTrue(rec["time_gap_ok"], rec)
                self.assertTrue(rec["memory_gap_ok"], rec)
                self.assertGreaterEqual(rec["slow_code_time_ms"],
                                        2 * rec["time_limit_ms"] * rec["time_multiplier"], rec)
                self.assertGreaterEqual(rec["hog_code_memory_mb"] - rec["memory_baseline_mb"],
                                        2 * rec["memory_limit_mb"], rec)
                self.assertEqual(rec["notes"], [])

    def test_slow_and_hog_code_no_worse_than_the_reference_fail_the_gap_checks(self):
        acc = MATRIX["python"][1]["ACC"]
        rec = self.recommendation(executor.run_job(**calibrate("python", acc, F_DRIVER,
                                                               slow_code=acc, hog_code=acc)))
        self.assertEqual(rec["gap_verified"], "both", rec)
        self.assertFalse(rec["time_gap_ok"], rec)
        self.assertFalse(rec["memory_gap_ok"], rec)
        self.assertTrue(any(n.startswith("Time gap too small") for n in rec["notes"]), rec)
        self.assertTrue(any(n.startswith("Memory gap too small") for n in rec["notes"]), rec)

    def test_slow_code_that_does_not_compile_fails_its_gap_check(self):
        rec = self.recommendation(executor.run_job(**calibrate(
            "cpp", MATRIX["cpp"][1]["ACC"], CPP_DRIVER, slow_code=MATRIX["cpp"][1]["CE"])))
        self.assertEqual(rec["gap_verified"], "runtime", rec)
        self.assertFalse(rec["time_gap_ok"], rec)
        self.assertTrue(any(n.startswith("slowCode failed to compile") for n in rec["notes"]), rec)
        self.assertIn("No hogCode supplied — memory limit not gap-verified.", rec["notes"])

    def test_a_failing_reference_is_the_verdict_and_recommends_nothing(self):
        cases = [CASES[0], {"input": "1 1", "expectedOutput": "3"}]
        report = self.verdict(executor.run_job(**calibrate("python", ADD, ADD_DRIVER, test_cases=cases)), "WA")
        self.assertNotIn("recommendation", report["calibration"])
        self.assertEqual(report["failed_testcase"]["index"], 1)
        self.assertEqual(report["total_correct"], 1)
        report = self.verdict(executor.run_job(**calibrate("cpp", MATRIX["cpp"][1]["RE"], CPP_DRIVER)), "RE")
        self.assertNotIn("recommendation", report["calibration"])

    def test_a_driver_that_only_prints_its_answer_fails_the_reference(self):
        printing = {"python": "from solution import f\nprint(f())\n",
                    "c": '#include <stdio.h>\n#include "solution.c"\nint main(void) { printf("%d\\n", f()); }\n'}
        for language, driver in printing.items():
            with self.subTest(language=language):
                report = self.verdict(executor.run_job(**calibrate(language, MATRIX[language][1]["ACC"], driver)), "WA")
                self.assertEqual(report["failed_testcase"]["reason"], "no answer written")
                self.assertNotIn("recommendation", report["calibration"])

    def test_repeated_calibration_measures_the_same_reference_judged_time(self):
        # gVisor's CPU count let the reference (the fastest of five) spread 27% over four
        # calibrations of this loop (ticket 22); the judged time is held to 10%.
        # The floor only shows that the loop ran. The host clock reads in ms, so the run needs
        # no set length (gVisor's 10 ms ticks did). It is half the dev box's fastest, 406 ms,
        # because the box's speed drifts: 406, then 580-720, then 420-440 ms in one session.
        a, b = (self.recommendation(executor.run_job(**calibrate("cpp", ONE_SECOND_LOOP, CPP_DRIVER)))["reference_time_ms"]
                for _ in range(2))
        self.assertGreater(min(a, b), 200, (a, b))
        self.assertLessEqual(abs(a - b), max(a, b) * 0.10, (a, b))

    def test_a_cpu_hog_on_the_executors_core_doubles_the_wall_time_but_not_the_judged_time(self):
        def fastest():
            samples = self.verdict(executor.run_job(**calibrate("cpp", ONE_SECOND_LOOP, CPP_DRIVER)),
                                   "ACC")["calibration"]["testcases"][0]["samples"]
            return min(s["time_ms"] for s in samples), min(s["wall_ms"] for s in samples)

        alone_ms, alone_wall_ms = fastest()
        with executor.hog():
            hogged_ms, hogged_wall_ms = fastest()
        self.assertLessEqual(abs(hogged_ms - alone_ms), alone_ms * 0.10, (alone_ms, hogged_ms))
        self.assertGreater(hogged_wall_ms, 1.6 * alone_wall_ms, (alone_wall_ms, hogged_wall_ms))


class TestWorkerFailures(unittest.TestCase):
    def assertWorkerFailure(self, response):
        self.assertEqual(response["status"], "FAILED", response)
        self.assertTrue(response["error"])
        self.assertNotIn("report", response)

    def test_malformed_messages_fail_and_the_executor_keeps_serving(self):
        self.assertWorkerFailure(executor.send(b"not json\n"))
        self.assertWorkerFailure(executor.send(b'{"method": "launch_missiles"}\n'))
        self.assertWorkerFailure(executor.send(b'{"method": "run_job", "job": {"job_id": "x"}}\n'))
        self.assertWorkerFailure(executor.send(b"\n"))
        response = executor.run_job(**python_job(ADD, ADD_DRIVER, test_cases=CASES))
        self.assertEqual(response["report"]["status_code"], "ACC", response)

    def test_too_many_test_cases(self):
        response = executor.run_job(**python_job(ADD, ADD_DRIVER, test_cases=CASES * 26))   # 52 > 50
        self.assertWorkerFailure(response)
        self.assertIn("52", response["error"])
        self.assertIn("50", response["error"])

    def test_out_of_range_limits_are_not_clamped(self):
        for limits, cap in (({"time_limit": 6000}, "5000"), ({"time_limit": 0}, "5000"),
                            ({"memory_limit": 129}, "128"), ({"memory_limit": 0}, "128")):
            with self.subTest(**limits):
                response = executor.run_job(**python_job(ADD, ADD_DRIVER, test_cases=CASES, **limits))
                self.assertWorkerFailure(response)
                self.assertIn(cap, response["error"])

    def test_oversize_code_and_input(self):
        big = "#" * (256 * 1024) + "\n"     # one byte over judgebox's 256 KiB
        case = {"input": "x" * (16 * 1024 * 1024 + 1), "expectedOutput": "1"}
        half = {"input": "x" * (12 * 1024 * 1024), "expectedOutput": "1"}       # 4 of them: 48 MiB + 4
        for name, job, cap in (("user code", python_job(ADD + big, ADD_DRIVER, test_cases=CASES), "262144"),
                               ("driver code", python_job(ADD, ADD_DRIVER + big, test_cases=CASES), "262144"),
                               ("input", python_job(ADD, ADD_DRIVER, test_cases=[case]), "16777216"),
                               ("total", python_job(ADD, ADD_DRIVER, test_cases=[half] * 4), "50331648")):
            with self.subTest(name):
                response = executor.run_job(**job)
                self.assertWorkerFailure(response)
                self.assertIn(cap, response["error"])

    def test_unsupported_language(self):
        job = python_job(ADD, ADD_DRIVER, test_cases=CASES)
        job["language"] = "cobol"
        response = executor.run_job(**job)
        self.assertWorkerFailure(response)
        self.assertIn("cobol", response["error"])


if __name__ == "__main__":
    unittest.main()
