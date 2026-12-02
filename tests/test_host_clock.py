"""
The host clock's arithmetic (host_clock.cpu_ns) on a fake cgroup and /proc tree, and
its readings while the consumer parses the largest response (ticket 31). The clock
connection itself is tested through Seam B (tests/test_consumer.py) and Seam A
(tests/test_selftest.py).
    .venv/bin/python -m unittest tests.test_host_clock -v   (no Redis, no containers;
                                                             about 1.5 GB of memory)
"""
import os
import shutil
import sys
import tempfile
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import host_clock
from executor import CLOCK_TIMEOUT_S
from tools import measure_clock_parse


def write(path, text):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w") as f:
        f.write(text)


class TestCount(unittest.TestCase):
    def setUp(self):
        self.root = tempfile.mkdtemp(prefix="host-clock-")
        self.addCleanup(shutil.rmtree, self.root)
        self.cgroup = os.path.join(self.root, "docker-abc.scope")
        self.proc = os.path.join(self.root, "proc")

    def process(self, pid, ppid, comm, threads):
        write(f"{self.proc}/{pid}/stat", f"{pid} ({comm}) S {ppid} {pid} {pid} 0 -1\n")
        for tid, on_cpu_ns in threads.items():
            write(f"{self.proc}/{pid}/task/{tid}/schedstat", f"{on_cpu_ns} 12345 67\n")

    def test_the_cgroup_total_less_the_processes_whose_parent_is_outside_it(self):
        write(f"{self.cgroup}/cpu.stat", "usage_usec 9000\nuser_usec 6000\nsystem_usec 3000\n")
        write(f"{self.cgroup}/cgroup.procs", "10\n11\n12\n20\n21\n30\n")
        self.process(10, 1, "exe", {10: 1_000_000})                                # gofer
        self.process(11, 1, "gvisor) sentry (x", {11: 2_000_000, 13: 500_000})     # the Sentry, two threads
        self.process(12, 1, "runsc-fd-parkin", {12: 250_000})                      # fd-parking
        self.process(20, 11, "gvisor_sentry", {20: 4_000_000})                     # a stub
        self.process(21, 20, "gvisor_sentry", {21: 8_000_000})                     # a stub's child
        # 30 exited between the listing and the read: nothing to subtract.
        self.assertEqual(host_clock.cpu_ns(self.cgroup, self.proc), 9_000_000 - 3_750_000)

    def test_a_thread_that_exits_mid_reading_leaves_its_siblings_counted(self):
        write(f"{self.cgroup}/cpu.stat", "usage_usec 9000\n")
        write(f"{self.cgroup}/cgroup.procs", "11\n")
        self.process(11, 1, "gvisor_sentry", {11: 2_000_000})
        os.makedirs(f"{self.proc}/11/task/12")      # listed, but gone before its schedstat is read
        self.assertEqual(host_clock.cpu_ns(self.cgroup, self.proc), 9_000_000 - 2_000_000)

    def test_an_unreadable_cgroup_raises(self):
        with self.assertRaises(OSError):
            host_clock.cpu_ns(self.cgroup, self.proc)


class TestWhileTheConsumerParses(unittest.TestCase):
    def test_a_reading_is_answered_in_time_while_the_consumer_parses_the_largest_response(self):
        parse_s, slowest_s = measure_clock_parse.measure()
        self.assertLess(slowest_s, CLOCK_TIMEOUT_S, f"the consumer read and parsed for {parse_s:.2f} s")


if __name__ == "__main__":
    unittest.main()
