"""
Load test: play the backend through a burst of submissions, then report the KPIs.

    .venv/bin/python tools/load_test.py --env dev | tee load-report.md

One problem, "search in a rotated sorted array" (LeetCode 33's limits: up to 5000
distinct values in [-10^4, 10^4]), 40 test cases, and a correct solution in each of the
7 languages: one RUN_CODE job per language per round (--rounds), XADDed back to back,
as the backend does when many users submit at once. Like the backend, it sends nothing
while the heartbeat key is missing. It waits for every result (Ctrl-C reports what came
back), then prints a Markdown report on stdout. Progress goes to stderr.

Where each number comes from:
  sent        the submission's stream ID (Redis's clock)
  picked up   the group's pending list, polled: Redis's clock less the entry's idle time
  done        the result's stream ID
  worker      the consumer's Prometheus page, read before and after the run; skipped
              when it can't be read (it listens on the worker host's 127.0.0.1 only)
RUN_CODE, not SUBMIT_CODE: only it reports each test case's time and memory, and a
correct solution runs all 40 under either.
"""
import argparse
import base64
import json
import math
import os
import platform
import random
import sys
import time
import urllib.request

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

import redis
from prometheus_client.parser import text_string_to_metric_families

from config import load_config
from languages import LANGUAGES

TASK = "RUN_CODE"
TIME_LIMIT_MS = 1000     # the problem's limits, as the backend sends them; each language's
MEMORY_LIMIT_MB = 128    # time multiplier and memory baseline apply on top (judge._resolve_limits)
TEST_CASES = 40
METRIC = "codinglemons_worker_"

# language: (user code, driver code). Each driver reads "n target" then n values from
# stdin and writes the answer to /stats/answer.txt (docs/driver-contract.md).
PROGRAMS = {
    "python": (r"""from typing import List


class Solution:
    def search(self, nums: List[int], target: int) -> int:
        lo, hi = 0, len(nums) - 1
        while lo <= hi:
            mid = (lo + hi) // 2
            if nums[mid] == target:
                return mid
            if nums[lo] <= nums[mid]:          # the left half is sorted
                if nums[lo] <= target < nums[mid]:
                    hi = mid - 1
                else:
                    lo = mid + 1
            elif nums[mid] < target <= nums[hi]:   # the right half is sorted
                lo = mid + 1
            else:
                hi = mid - 1
        return -1
""", r"""import sys
from solution import Solution

n, target, *nums = map(int, sys.stdin.read().split())
r = Solution().search(nums[:n], target)
with open('/stats/answer.txt', 'w') as out:
    out.write(f'{r}\n')
"""),
    "java": (r"""class Solution {
    public int search(int[] nums, int target) {
        int lo = 0, hi = nums.length - 1;
        while (lo <= hi) {
            int mid = lo + (hi - lo) / 2;
            if (nums[mid] == target) return mid;
            if (nums[lo] <= nums[mid]) {
                if (nums[lo] <= target && target < nums[mid]) hi = mid - 1; else lo = mid + 1;
            } else {
                if (nums[mid] < target && target <= nums[hi]) lo = mid + 1; else hi = mid - 1;
            }
        }
        return -1;
    }
}
""", r"""import java.nio.file.Files;
import java.nio.file.Path;

public class Main {
    public static void main(String[] args) throws Exception {
        String[] t = new String(System.in.readAllBytes()).trim().split("\\s+");
        int n = Integer.parseInt(t[0]), target = Integer.parseInt(t[1]);
        int[] nums = new int[n];
        for (int i = 0; i < n; i++) nums[i] = Integer.parseInt(t[i + 2]);
        int r = new Solution().search(nums, target);
        Files.writeString(Path.of("/stats/answer.txt"), r + "\n");
    }
}
"""),
    "cpp": (r"""class Solution {
public:
    int search(vector<int>& nums, int target) {
        int lo = 0, hi = (int)nums.size() - 1;
        while (lo <= hi) {
            int mid = lo + (hi - lo) / 2;
            if (nums[mid] == target) return mid;
            if (nums[lo] <= nums[mid]) {
                if (nums[lo] <= target && target < nums[mid]) hi = mid - 1; else lo = mid + 1;
            } else {
                if (nums[mid] < target && target <= nums[hi]) lo = mid + 1; else hi = mid - 1;
            }
        }
        return -1;
    }
};
""", r"""#include <bits/stdc++.h>
using namespace std;
#include "solution.cpp"

int main() {
    ios::sync_with_stdio(false);
    cin.tie(nullptr);
    int n, target;
    cin >> n >> target;
    vector<int> nums(n);
    for (int& x : nums) cin >> x;
    int r = Solution().search(nums, target);
    ofstream out("/stats/answer.txt");
    out << r << '\n';
    out.close();
    return out.fail() ? 1 : 0;
}
"""),
    "c": (r"""int search(int* nums, int numsSize, int target) {
    int lo = 0, hi = numsSize - 1;
    while (lo <= hi) {
        int mid = lo + (hi - lo) / 2;
        if (nums[mid] == target) return mid;
        if (nums[lo] <= nums[mid]) {
            if (nums[lo] <= target && target < nums[mid]) hi = mid - 1; else lo = mid + 1;
        } else {
            if (nums[mid] < target && target <= nums[hi]) lo = mid + 1; else hi = mid - 1;
        }
    }
    return -1;
}
""", r"""#include <stdio.h>
#include <stdlib.h>
#include "solution.c"

int main(void) {
    int n, target;
    if (scanf("%d %d", &n, &target) != 2) return 1;
    int *nums = malloc(sizeof(int) * n);
    for (int i = 0; i < n; i++)
        if (scanf("%d", &nums[i]) != 1) return 1;
    int r = search(nums, n, target);
    FILE *out = fopen("/stats/answer.txt", "w");
    if (!out) return 1;
    fprintf(out, "%d\n", r);
    return fclose(out) != 0;
}
"""),
    "go": (r"""package main

func search(nums []int, target int) int {
	lo, hi := 0, len(nums)-1
	for lo <= hi {
		mid := lo + (hi-lo)/2
		if nums[mid] == target {
			return mid
		}
		if nums[lo] <= nums[mid] {
			if nums[lo] <= target && target < nums[mid] {
				hi = mid - 1
			} else {
				lo = mid + 1
			}
		} else if nums[mid] < target && target <= nums[hi] {
			lo = mid + 1
		} else {
			hi = mid - 1
		}
	}
	return -1
}
""", r"""package main

import (
	"bufio"
	"fmt"
	"os"
)

func main() {
	in := bufio.NewReader(os.Stdin)
	var n, target int
	fmt.Fscan(in, &n, &target)
	nums := make([]int, n)
	for i := range nums {
		fmt.Fscan(in, &nums[i])
	}
	r := search(nums, target)
	if os.WriteFile("/stats/answer.txt", []byte(fmt.Sprintln(r)), 0o644) != nil {
		os.Exit(1)
	}
}
"""),
    "javascript": (r"""/**
 * @param {number[]} nums
 * @param {number} target
 * @return {number}
 */
var search = function (nums, target) {
    let lo = 0, hi = nums.length - 1;
    while (lo <= hi) {
        const mid = (lo + hi) >> 1;
        if (nums[mid] === target) return mid;
        if (nums[lo] <= nums[mid]) {
            if (nums[lo] <= target && target < nums[mid]) hi = mid - 1; else lo = mid + 1;
        } else {
            if (nums[mid] < target && target <= nums[hi]) lo = mid + 1; else hi = mid - 1;
        }
    }
    return -1;
};
module.exports = { search };
""", r"""const fs = require('fs');
const { search } = require('./solution');

const [n, target, ...nums] = fs.readFileSync(0, 'utf8').trim().split(/\s+/).map(Number);
const r = search(nums.slice(0, n), target);
fs.writeFileSync('/stats/answer.txt', `${r}\n`);
"""),
    "rust": (r"""pub struct Solution;

impl Solution {
    pub fn search(nums: Vec<i32>, target: i32) -> i32 {
        let (mut lo, mut hi) = (0i32, nums.len() as i32 - 1);
        while lo <= hi {
            let mid = lo + (hi - lo) / 2;
            let (l, m, h) = (nums[lo as usize], nums[mid as usize], nums[hi as usize]);
            if m == target {
                return mid;
            }
            if l <= m {
                if l <= target && target < m { hi = mid - 1 } else { lo = mid + 1 }
            } else if m < target && target <= h {
                lo = mid + 1
            } else {
                hi = mid - 1
            }
        }
        -1
    }
}
""", r"""mod solution;

use std::io::Read;

fn main() {
    let mut input = String::new();
    std::io::stdin().read_to_string(&mut input).expect("read the input");
    let mut values = input.split_ascii_whitespace().map(|x| x.parse::<i32>().expect("an integer"));
    let n = values.next().expect("n") as usize;
    let target = values.next().expect("target");
    let nums: Vec<i32> = values.take(n).collect();
    let r = solution::Solution::search(nums, target);
    std::fs::write("/stats/answer.txt", format!("{}\n", r)).expect("write the answer");
}
"""),
}


def test_cases(seed: int = 33) -> list:
    """The classic edge cases, then random rotations of 10 to 5000 values: TEST_CASES in all."""
    rng = random.Random(seed)

    def case(nums, target):
        return {"input": f"{len(nums)} {target}\n{' '.join(map(str, nums))}\n",
                "expectedOutput": str(nums.index(target) if target in nums else -1)}

    small = [4, 5, 6, 7, 0, 1, 2]
    cases = [case([1], 1), case([1], 0), case([3, 1], 1), case([1, 3], 3), case([3, 1], 2),
             case(small, 0), case(small, 3), case(small, 4), case(small, 2), case(small, 7),
             case(sorted(small), 0), case(sorted(small), 7)]
    sizes = (10, 100, 1000, 2500, 5000)
    while len(cases) < TEST_CASES:
        n = sizes[len(cases) % len(sizes)]
        nums = sorted(rng.sample(range(-10**4, 10**4 + 1), n))
        k = rng.randrange(n)
        nums = nums[k:] + nums[:k]
        # Every third target is any value in range, so most of those are absent.
        target = rng.choice(nums) if len(cases) % 3 else rng.randrange(-10**4, 10**4 + 1)
        cases.append(case(nums, target))
    return cases


def b64(text: str) -> str:
    return base64.b64encode(text.encode()).decode()


def ms(stream_id: str) -> int:
    """A stream ID's time: Redis's clock, in ms."""
    return int(stream_id.split("-")[0])


def pct(values, p):
    """The p-th percentile, nearest rank; None if there are no values."""
    v = sorted(x for x in values if x is not None)
    return v[max(0, math.ceil(p / 100 * len(v)) - 1)] if v else None


def sec(value_ms) -> str:
    return "–" if value_ms is None else f"{value_ms / 1000:.2f} s"


def spread(values, fmt=sec) -> str:
    """p50 / p95 / max."""
    values = list(values)
    return " / ".join(fmt(pct(values, p)) for p in (50, 95, 100))


def scrape(port: int):
    """The consumer's metrics as {(name, labels): value}; None if its page can't be read."""
    try:
        with urllib.request.urlopen(f"http://127.0.0.1:{port}/metrics", timeout=2) as page:
            text = page.read().decode()
    except OSError:
        return None
    return {(s.name, tuple(sorted(s.labels.items()))): s.value
            for family in text_string_to_metric_families(text) for s in family.samples}


def main():
    parser = argparse.ArgumentParser(description="Play the backend through a burst of submissions; report the KPIs.")
    parser.add_argument("--env", help="Environment name (dev -> .env.dev), as main.py takes it. Defaults to .env")
    parser.add_argument("--rounds", type=int, default=1, help="Jobs per language (default 1)")
    parser.add_argument("--timeout", type=int, default=1800, help="Seconds to wait for the results (default 1800)")
    args = parser.parse_args()

    config = load_config(os.path.join(ROOT, f".env.{args.env}" if args.env else ".env"))
    rc = config.redis
    r = redis.Redis(host=rc.host, port=rc.port, username=rc.username or None,
                    password=rc.password or None, decode_responses=True)
    if not r.exists(rc.heartbeat_key):
        sys.exit(f"The heartbeat key {rc.heartbeat_key} is missing: no slot is ready, so the backend wouldn't "
                 "send work either. Start the executor container and the consumer, and wait for the self-test.")

    cases = test_cases()
    namespace = {}
    exec(PROGRAMS["python"][0], namespace)      # the test cases' own check: the Python solution agrees
    for c in cases:
        n, target, *nums = map(int, c["input"].split())
        assert str(namespace["Solution"]().search(nums, target)) == c["expectedOutput"], c["input"][:80]

    run = os.urandom(3).hex()
    jobs = [{"jobId": f"load-{run}-{round_}-{language}", "language": language, "task": TASK,
             "timeLimit": TIME_LIMIT_MS, "memoryLimit": MEMORY_LIMIT_MB,
             "userCode": b64(user), "driverCode": b64(driver), "testCases": cases}
            for round_ in range(1, args.rounds + 1) for language, (user, driver) in PROGRAMS.items()]

    before = scrape(config.metrics_port)
    redis_memory_before = r.info("memory")["used_memory"]
    last = (r.xrevrange(rc.result_stream_key, count=1) or [("0-0", None)])[0][0]
    started = time.strftime("%Y-%m-%d %H:%M:%S")
    rows, by_stream_id = {}, {}
    for job in jobs:
        stream_id = r.xadd(rc.stream_key, {"body": json.dumps(job)})
        by_stream_id[stream_id] = job["jobId"]
        rows[job["jobId"]] = {"language": job["language"], "sent": ms(stream_id)}
    print(f"Sent {len(jobs)} jobs ({len(jobs) * TEST_CASES} test cases) back to back. Waiting for the results...",
          file=sys.stderr)

    beats = missed_beats = 0
    deadline = time.monotonic() + args.timeout
    try:
        while time.monotonic() < deadline and any("done" not in row for row in rows.values()):
            for _, entries in r.xread({rc.result_stream_key: last}, count=100, block=200):
                for last, fields in entries:
                    result = json.loads(fields["body"])
                    row = rows.get(result["job_id"])
                    if row is None or "done" in row:
                        continue
                    row["done"], row["result"] = ms(last), result
                    report = json.loads(result.get("execution_report") or "{}")
                    print(f"  {sum('done' in x for x in rows.values())}/{len(rows)} {row['language']:<10} "
                          f"{report.get('status_code', result['status'])} "
                          f"{report.get('total_correct', 0)}/{report.get('total_testcases', TEST_CASES)} "
                          f"after {sec(row['done'] - row['sent'])}", file=sys.stderr)
            seconds, micros = r.time()
            now = seconds * 1000 + micros // 1000
            # The consumer's keep-alive resets an entry's idle time, but not before the
            # first poll after its delivery, so the first sighting dates the pick-up.
            for entry in r.xpending_range(rc.stream_key, rc.consumer_group, min="-", max="+", count=1000):
                job_id = by_stream_id.get(entry["message_id"])
                if job_id:
                    row = rows[job_id]
                    row.setdefault("picked", now - entry["time_since_delivered"])
                    row["deliveries"] = max(row.get("deliveries", 1), entry["times_delivered"])
            beats += 1
            missed_beats += not r.exists(rc.heartbeat_key)
    except KeyboardInterrupt:
        print("Interrupted: reporting what came back.", file=sys.stderr)

    after = scrape(config.metrics_port)
    metrics = before is not None and after is not None
    group = next((g for g in r.xinfo_groups(rc.stream_key) if g["name"] == rc.consumer_group), {})
    redis_memory_after = r.info("memory")["used_memory"]
    print(build_report(args, rc, started, rows, before, after if metrics else None, group, beats, missed_beats,
                       redis_memory_before, redis_memory_after, r.xlen(rc.result_stream_key),
                       len(config.executor_sockets)))


def build_report(args, rc, started, rows, before, after, group, beats, missed_beats,
                 redis_memory_before, redis_memory_after, result_stream_length, sockets) -> str:
    def delta(name, **labels):
        key = (METRIC + name, tuple(sorted(labels.items())))
        return after.get(key, 0) - before.get(key, 0)

    def mean_delta(name, **labels):
        count = delta(name + "_count", **labels)
        return delta(name + "_sum", **labels) * 1000 / count if count else None

    for row in rows.values():
        result = row.get("result") or {}
        row["report"] = json.loads(result.get("execution_report") or "{}")
        row["tests"] = row["report"].get("test_results") or []
        picked, done = row.get("picked"), row.get("done")
        # The pick-up is dated to the ms from idle time, so it may read a ms before the send.
        row["wait"] = max(0, picked - row["sent"]) if picked is not None else None
        row["service"] = done - picked if picked is not None and done is not None else None
        row["e2e"] = done - row["sent"] if done is not None else None

    all_rows = list(rows.values())
    back = [x for x in all_rows if "done" in x]
    accepted = [x for x in back if x["report"].get("status_code") == "ACC"]
    failed = [x for x in back if x["result"]["status"] == "FAILED"]
    tests_run = sum(len(x["tests"]) for x in back)
    tests_passed = sum(x["report"].get("total_correct", 0) for x in back)
    first_sent = min(x["sent"] for x in all_rows)
    makespan = max((x["done"] for x in back), default=first_sent) - first_sent
    slots = int(after.get((METRIC + "slots", ()), sockets)) if after else sockets

    # Backlog: jobs sent and not yet picked up, at its highest.
    events = sorted([(x["sent"], 1) for x in all_rows] +
                    [(x["picked"], -1) for x in all_rows if x.get("picked") is not None])
    depth = peak_backlog = 0
    for _, step in events:
        depth += step
        peak_backlog = max(peak_backlog, depth)
    # Hand-off: from a result's publish to the next waiting job's pick-up (one slot: exact).
    dones = sorted(x["done"] for x in back)
    handoffs = []
    for x in all_rows:
        before_pick = [d for d in dones if x.get("picked") is not None and d <= x["picked"]]
        if before_pick and x["sent"] < before_pick[-1]:
            handoffs.append(x["picked"] - before_pick[-1])
    busy = sum(x["service"] for x in all_rows if x["service"] is not None)
    services = [x["service"] for x in all_rows if x["service"] is not None]
    mean_service = sum(services) / len(services) if services else None

    out = []
    say = out.append
    say("# Load test report: search in a rotated sorted array\n")
    say(f"- **Run:** {started}, from {platform.node()}, Redis {rc.host}:{rc.port}")
    say(f"- **Load:** {len(all_rows)} {TASK} jobs ({len(PROGRAMS)} languages × {args.rounds} round(s)), "
        f"{TEST_CASES} test cases each, all sent back to back")
    say(f"- **Problem limits:** {TIME_LIMIT_MS} ms and {MEMORY_LIMIT_MB} MB per test case, before each "
        "language's time multiplier and memory baseline")
    say(f"- **Worker metrics:** {'read before and after the run' if after else 'not readable: worker sections skipped'}\n")

    say("## Headline KPIs\n")
    say("| KPI | Value |\n|---|---|")
    say(f"| Results back | {len(back)} of {len(all_rows)} jobs |")
    say(f"| Accepted | {len(accepted)} of {len(all_rows)} jobs ({100 * len(accepted) / len(all_rows):.0f}%) |")
    say(f"| Worker failures (FAILED) | {len(failed)} |")
    say(f"| Test cases passed | {tests_passed} of {tests_run} run |")
    say(f"| Burst drained in (first sent → last result) | {sec(makespan)} |")
    if makespan:
        say(f"| Throughput | {len(back) * 60000 / makespan:.1f} jobs/min, {tests_run * 1000 / makespan:.1f} test cases/s |")
    say(f"| End-to-end latency p50 / p95 / max | {spread(x['e2e'] for x in all_rows)} |")
    say(f"| Queue wait p50 / p95 / max | {spread(x['wait'] for x in all_rows)} |")
    say(f"| Service time p50 / p95 / max | {spread(services)} |")
    say(f"| Peak backlog (sent, not yet picked up) | {peak_backlog} jobs |")
    if makespan:
        say(f"| Slot utilisation (busy ÷ (drain time × {slots} slot(s))) | {100 * busy / (makespan * slots):.0f}% |")
    say(f"| Hand-off (result published → next job picked up) p50 / max | "
        f"{' / '.join(f'{v} ms' if v is not None else '–' for v in (pct(handoffs, 50), pct(handoffs, 100)))} |")
    say(f"| Redeliveries | {sum(x.get('deliveries', 1) - 1 for x in all_rows)} |")
    say(f"| Heartbeat present | {beats - missed_beats} of {beats} checks |")
    if mean_service:
        say(f"| Capacity at this mix (60 s ÷ mean service time × slots) | "
            f"{60000 / mean_service * slots:.1f} jobs/min |")
    say("")

    say("## Per job, in the order sent\n")
    say("| # | Job | Language | Result | Passed | Queue wait | Service | End-to-end | Deliveries |")
    say("|---|---|---|---|---|---|---|---|---|")
    for i, (job_id, x) in enumerate(rows.items(), 1):
        status = x["report"].get("status_code") or (x["result"]["status"] if "result" in x else "no result")
        say(f"| {i} | {job_id} | {x['language']} | {status} | {x['report'].get('total_correct', '–')}"
            f"/{x['report'].get('total_testcases', TEST_CASES)} | {sec(x['wait'])} | {sec(x['service'])} | "
            f"{sec(x['e2e'])} | {x.get('deliveries', 1)} |")
    say("")

    say("## Per language\n")
    say("Judged time is the host clock over each test case's jail, less an empty jail's (ADR-0006). "
        "Wall per test case is (service time − compile) ÷ test cases; jail overhead is that less the median judged time.\n")
    say("| Language | Limits (time / memory) | Compile | Executor time | Service time | Judged time per test case "
        "p50 / p95 / max | Slowest vs limit | Peak memory (vs limit) | Wall per test case | Jail overhead |")
    say("|---|---|---|---|---|---|---|---|---|---|")
    for language in PROGRAMS:
        lang = LANGUAGES[language]
        time_limit = math.ceil(TIME_LIMIT_MS * lang.time_multiplier)
        memory_limit = MEMORY_LIMIT_MB + lang.memory_baseline_mb
        mine = [x for x in all_rows if x["language"] == language]
        times = [t["time_ms"] for x in mine for t in x["tests"]]
        memory = max((t["memory_mb"] for x in mine for t in x["tests"]), default=None)
        compile_ms = mean_delta("compile_duration_seconds", language=language) if after else None
        executor_ms = mean_delta("job_duration_seconds", language=language, task=TASK) if after else None
        service = [x["service"] for x in mine if x["service"] is not None]
        mean = sum(service) / len(service) if service else None
        wall = (mean - (compile_ms or 0)) / TEST_CASES if mean is not None else None
        say(f"| {lang.name} | {time_limit} ms / {memory_limit} MB | {sec(compile_ms)} | {sec(executor_ms)} | "
            f"{sec(mean)} | {spread(times, lambda v: '–' if v is None else f'{v} ms')} | "
            f"{f'{100 * max(times) / time_limit:.0f}%' if times else '–'} | "
            f"{f'{memory} MB ({100 * memory / memory_limit:.0f}%)' if memory is not None else '–'} | "
            f"{f'{wall:.0f} ms' if wall is not None else '–'} | "
            f"{f'{wall - pct(times, 50):.0f} ms' if wall is not None and times else '–'} |")
    say("")

    say("## Worker health\n")
    if after:
        ready = [k for k, v in after.items() if k[0] == METRIC + "slot_ready" and v == 1]
        say(f"- **Slots:** {slots}, ready now: {len(ready)}, holding a job now: "
            f"{int(after.get((METRIC + 'slots_busy', ()), 0))}")
        checks = {}
        for (name, labels), value in after.items():
            if name == METRIC + "self_test_check_status":
                checks.setdefault({1: "passed", 0: "FAILED", -1: "not applicable"}[int(value)], []).append(
                    dict(labels)["check"])
        passed = len(checks.pop("passed", []))
        say(f"- **Self-test checks:** {passed} passed; " + ("; ".join(
            f"{state}: {', '.join(sorted(names))}" for state, names in sorted(checks.items())) or "none failed"))
        counted = {}
        for (name, labels), value in after.items():
            if name == METRIC + "jobs_total" and dict(labels).get("task") == TASK:
                d = value - before.get((name, labels), 0)
                if d:
                    key = f"{dict(labels)['status']} {dict(labels)['verdict']}".strip()
                    counted[key] = counted.get(key, 0) + int(d)
        say("- **Results the consumer counted** (all jobs in this window, not only this run's): "
            + (", ".join(f"{k} × {v}" for k, v in sorted(counted.items())) or "none"))
        say(f"- **Redis errors in the consumer:** {int(delta('redis_errors_total'))}")
    else:
        say("- The consumer's metrics page could not be read (it listens on 127.0.0.1 of the worker's host).")
    say(f"- **Submission stream after the run:** {group.get('lag', '–')} entries not yet read by the group, "
        f"{group.get('pending', '–')} read but not acked")
    say(f"- **Redis memory used:** {redis_memory_before / 2**20:.1f} MB before, {redis_memory_after / 2**20:.1f} MB after; "
        f"result stream holds {result_stream_length} entries (capped at {rc.result_stream_maxlen})")
    say("")

    problems = [x for x in all_rows if x["report"].get("status_code") != "ACC"]
    if problems:
        say("## Jobs that weren't accepted\n")
        for x in problems:
            job_id = next(k for k, v in rows.items() if v is x)
            if "result" not in x:
                say(f"- **{job_id}**: no result in time; if it's still in the stream, the worker will run it later.")
                continue
            report, result = x["report"], x["result"]
            say(f"- **{job_id}** ({x['language']}): " + " ".join(filter(None, (
                report.get("status_code") or result["status"], report.get("status_msg"), result.get("error")))))
            if report.get("compile_error"):
                say(f"  - compile error: `{report['compile_error'][:300]!r}`")
            for t in [t for t in x["tests"] if t["status"] != "PASSED"][:3]:
                say(f"  - test case {t['index']}: {t['status']}, reason {t.get('reason')}, "
                    f"expected {t['expected_output']!r}, got {t['actual_output'][:80]!r}, stderr {t['stderr'][:200]!r}")
    return "\n".join(out)


if __name__ == "__main__":
    main()
