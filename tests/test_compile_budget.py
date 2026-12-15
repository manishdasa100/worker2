"""
Fast, sandbox-free: a job's compile commands share one time budget and one wall
budget (ticket 30). No submission can make a compiler wait, so Seam A never
reaches the wall budget. The judged and wall times here are scripted.
    .venv/bin/python -m unittest tests.test_compile_budget -v
"""
import asyncio
import os
import sys
import unittest
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from config import WorkerConfig
from judge import Judge
from sandbox import SandboxResult


class Commands:
    """A language with `count` compile commands."""
    compile_toolchain = None

    def __init__(self, count):
        self.count = count

    def compile_commands(self):
        return [[f"command {i}"] for i in range(1, self.count + 1)]


class ScriptedSandbox:
    """
    Each compile command uses the next scripted (judged ms, wall ms), and is classified on
    them as sandbox.py does. Its wall time moves `now`, the judge's clock.
    """

    def __init__(self, used):
        self.used = used
        self.now = 0.0
        self.given = []     # the (time limit, wall limit) each command got, in ms

    async def compile(self, *, time_limit_ms, wall_limit_ms, **_):
        self.given.append((time_limit_ms, wall_limit_ms))
        time_ms, wall_ms = self.used[len(self.given) - 1]
        self.now += wall_ms / 1000
        hit = "cpu" if time_ms > time_limit_ms else "wall" if wall_ms > wall_limit_ms else None
        return SandboxResult(stdout="", stderr="", nsjail_log="", exit_code=0, time_limit_hit=hit,
                             oom_killed=False, runtime_ms=time_ms, signal=None, time_ms=time_ms)


def compile_phase(used, commands):
    """Compile with COMPILE_TIMEOUT 30 s: 30 s of judged time and 61 s of wall time."""
    config = WorkerConfig()
    config.execution.compile_timeout = 30
    judge = Judge(config)
    sandbox = judge.sandbox = ScriptedSandbox(used)
    with mock.patch("judge.time") as clock:
        clock.monotonic.side_effect = lambda: sandbox.now
        outcome = asyncio.run(judge._compile(Commands(commands), ""))
    return outcome, sandbox.given


class TestCompileBudget(unittest.TestCase):
    def test_each_compile_command_gets_the_time_and_wall_time_left(self):
        # The second command waits (40 s of wall time, 1 s judged): the third gets less
        # wall time than judged time.
        outcome, given = compile_phase([(4000, 5000), (1000, 40000), (2000, 2000)], commands=3)
        self.assertTrue(outcome.ok, outcome)
        self.assertEqual(given, [(30000, 61000), (26000, 56000), (25000, 16000)])

    def test_no_compile_command_starts_once_either_budget_is_spent(self):
        # The second command's script is what it would use if it started.
        for spent, used in (("time", [(30000, 31000), (0, 0)]),     # all 30 s of judged time
                            ("wall", [(1000, 61000), (0, 0)])):     # all 61 s of wall time
            with self.subTest(spent=spent):
                outcome, given = compile_phase(used, commands=2)
                self.assertEqual(len(given), 1, given)      # the second never started
                self.assertEqual((outcome.ok, outcome.error_message), (False, "Compilation timed out"))


if __name__ == "__main__":
    unittest.main()
