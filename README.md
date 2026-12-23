# CodingLemons worker2

Executes untrusted user submissions for a LeetCode-style judge and returns
verdicts. A clean rebuild of `../worker` that keeps the proven execution core
and closes its security gaps. Same Redis streams, payloads and heartbeat key as
before, apart from the additive fields, the `worker_type` rename, the removed
`error_message` and `internal_error`, and CALIBRATE's time fields below.

## Contract (the backend depends on it)

- **Submissions**: consumed from `stream:pending-submissions` (group `workers`).
  Entry field `body` = JSON `{jobId, language, userCode(b64), driverCode(b64),
  task, timeLimit(CPU-ms), memoryLimit(MB), testCases:[{input,expectedOutput}],
  slowCode?, hogCode?, checker?}`. `checker` = `{mode: exact|tokens|float,
  absEpsilon?, relEpsilon?}` (epsilons default to 1e-6) compares the answer;
  without it the comparison is exact, line by line. The answer is what the
  driver writes to `/stats/answer.txt`, never what the program prints
  (`docs/driver-contract.md`). A job over a worker cap (5000 ms,
  128 MB, 50 test cases, 256 KiB each of user and driver code, 16 MiB of input
  per test case, 48 MiB of input plus expected output) or with an unknown
  checker is published `FAILED` with an `error` naming the cap; nothing is clamped.
- **Test outcomes** (in `test_results` / `failed_testcase`): each carries
  `time_ms`, the judged time (ADR-0006: the host clock over its jail, less an
  empty jail's), and each that failed on an error or a limit a `reason` (`exit code 1`,
  `exit code 1: IndexError`, `exit code 1: stack limit exceeded`,
  `signal SIGABRT: std::out_of_range`, `signal SIGSEGV`,
  `forbidden syscall`, `cpu time limit exceeded`, `wall time limit exceeded`,
  `no answer written`, `answer limit exceeded`, ...). `actual_output` is the
  answer as written, possibly several lines; `std_output` is everything printed.
  `../worker`'s `error_message` is gone: `reason` and `stderr` carry it.
- **Results**: XADD'd to `stream:execution-results`. Entry field `body` = JSON
  `{job_id, status: COMPLETED|FAILED, worker_type: "GVISOR_WORKER",
  execution_report: <JSON string, COMPLETED only>, error?: <string, FAILED only>}`.
  `worker_type` was `NSJAIL_WORKER`; the backend must accept the new value
  before this worker publishes to production. The report has no
  `internal_error`: an internal error (`IE`) or an unsupported language (`UL`)
  is published `FAILED`, with the text in `error`, as in `../worker`.
- **Liveness**: key `executor:nsjail:heartbeat` (SET+EX, existence-gated). The
  backend only enqueues while it exists. Shared by all workers; never deleted.
  Refreshed only while at least one slot's executor reports ready.
- **Retries**: a job delivered a third time (its executor died, or stopped
  answering, twice) is published `FAILED` with error `retries exhausted`
  instead of being run again.
- **Tasks**: `RUN_CODE` (run all, report each), `SUBMIT_CODE` (stop at first
  fail), `CALIBRATE` (measure a reference solution to derive a problem's limits).
  CALIBRATE's time fields are judged time (`reference_time_ms`,
  `slow_code_time_ms`, each sample's `time_ms`); `../worker`'s `reference_cpu_ms`,
  `slow_code_cpu_ms`, `cpu_ms` and `cpu_ms_stats` are gone. So are the samples'
  `runtime_ms` and `runtime_ms_stats`, which repeated `driver_ms` or `time_ms`;
  the report's own `runtime_ms` stays.

## Architecture

```
Consumer, on the host (holds the Redis credentials, no judging code):
main.py        startup: config, validation, JSON logs on stdout
consumer.py    async loop: readiness, free-slot reads, run_job to executors, liveness, keep-alive, draining, metrics
host_clock.py  serves each executor its slot's host clock over a clock connection, from a process per slot (ADR-0006)
redis_io.py    ALL Redis: consume / ack / touch / beat / publish / backlog (at-least-once, 3-delivery limit)
monitoring/    config.alloy: Grafana Alloy on the VM, metrics and logs to Grafana Cloud; alerts.yml: its alert rules
deploy/        codinglemons-consumer.service: the consumer's systemd unit; tmpfiles.conf: the socket directories;
               push-image.sh: build the image off the VM and push it to OCIR; run-executor.sh: a slot's executor container

Executor, one per slot in a runsc container (Dockerfile; no secrets, no network):
executor.py    answers run_job and ready on its unix socket, one job at a time; reads the host clock
judge.py       verdict pipeline: compile (sandboxed) -> run tests -> classify
calibrate.py   CALIBRATE: measure reference + slow/hog gap verification
sandbox.py     nsjail wrapper; run + compile profiles; TLE on the judged time, cgroup metrics
cgroups.py     per-jail cgroups on runsc's v1 cgroupfs
languages/     declarative handlers (write_files / compile_commands / run_command)
sandbox/       run.cfg + compile.cfg (jail profiles), run.kafel + compile.kafel (seccomp), the jails' passwd + group
tools/         profile_syscalls.py: strace the toolchains to re-check the seccomp policies;
               measure_rlimit_as.py: bisect the run phase's address-space limit per language;
               measure_clock_parse.py: the host clock's slowest reading while the consumer parses
```

Separation of concerns is the structural change from worker1: transport,
judging, and sandboxing no longer bleed into each other.

**The host clock** (ADR-0006) is the host kernel's count of the CPU time a
slot's sandboxed processes use. The executor can't read it from inside gVisor,
so the consumer serves it. For each slot, a **clock process** that the
consumer starts opens a **clock connection** to the executor's socket
(`{"method": "clock"}`) and keeps it open, reopening it after a drop. It is a
process, not a thread: a thread waits for the GIL, and `json.loads` keeps the GIL
for seconds on the largest response (ticket 31), past the 1 s the executor waits
for a reading. The consumer starts a clock process again if it dies. The executor sends an empty line whenever it
wants a reading, and the consumer answers `{"cpu_ns": <count>}`. The count is
`usage_usec` in the `cpu.stat` of the slot container's host cgroup, less the
on-CPU time (`/proc/<pid>/task/*/schedstat`) of gVisor's own processes in it:
the Sentry, the gofer and fd-parking, the processes whose parent is outside the
cgroup. The consumer finds the cgroup without Docker access, from the socket's
peer: `SO_PEERCRED` gives runsc's gofer, and its `/proc/<pid>/cgroup` gives the
scope. Without a working clock connection the executor isn't ready (the
`host_clock` check, taken on every `ready` and before every job), and a job that
loses the clock mid-run is a worker failure.

**What bounds a job.** Each jail is bounded on its own: the watchdog's limits,
nsjail's two backstops, and an outer timeout 10 s above them that kills the
jail and waits at most 5 s for it (the CPU / TLE row below). All of those run
on the executor's event loop, so two more bounds sit above them, one for each
fault that stops an executor answering (ticket 28):

- **A blocked event loop**, such as a system call that never returns. While the
  executor holds a job or a self-test, a progress timer runs in a thread of its
  own (`faulthandler`). Each jail sets it to the jail's outer timeout plus 15 s,
  and between two jails it is `BETWEEN_JAILS_TIMEOUT_S` (default 30). When it
  runs out, the executor logs every thread's stack and exits. Docker's restart
  policy starts it again, and the job is delivered again, as after a crash.
- **A wedged container**: gVisor itself is stuck, so even that thread stops. A
  live executor answers `ready` during a job, and the consumer asks every slot
  at each heartbeat interval, busy ones too. A busy slot that misses
  `MISSED_READY_CHECKS` (default 3) checks in a row is failed until it answers
  ready again, and its job is left unacked for redelivery. The consumer has no
  Docker access, so a wedged container stays out until someone restarts it
  (VM runbook, section 6).

So a job that hangs every executor it reaches is published `FAILED`,
`retries exhausted`, on its third delivery.

## Security model (defense in depth)

Every execution — **including compilation** — runs inside nsjail, inside an
executor container under gVisor (`runsc`, `--network=none`). The executor is
root in its container (with gVisor's `CAP_SYS_ADMIN`, to mount workspaces); each
jail runs as one unprivileged user mapped to the slot's own host uid
(`JAIL_UID`, ≥ 61000: 61001 for slot 1, 61002 for slot 2), which owns nothing.
Each slot's executor is pinned to a physical core of its own; the consumer, the
OS, Redis and Docker share another.

The executor container has no network interface but loopback and no
credentials: nothing in its environment, and the image holds only the
executor's code (`.dockerignore`). The consumer, the only holder of the Redis
credentials, runs as a user of its own with no Docker access. A memory ceiling
on the executor container keeps a runaway executor from taking the VM's Redis
down with it. That holds for one slot: two slots' ceilings add up to the whole
4 GB VM, which the memory review before a second slot has to weigh (ticket 19).

| Boundary | Enforced by |
|---|---|
| No host filesystem | tmpfs `/`, the language's toolchain paths read-only (none for a static binary) + the code dir; no `/proc` or `/sys`; fake `/etc/passwd` and `/etc/group`; `/dev` holds null, zero and urandom |
| Workspace | a fresh tmpfs per job, 64 MB and 1024 inodes, unmounted afterwards: compiles can't fill the disk and nothing reaches the next job |
| No network | empty net namespace |
| No privileges | user namespace, `no_new_privs`, all caps dropped |
| CPU / TLE | executor watchdog reads the host clock every 10 ms and kills when the judged time passes the limit plus its overshoot (`cpu time limit exceeded`; a test case that ends inside the overshoot runs again, at most twice, and is TLE only if no run comes in under the limit), or at a wall limit of 2 × limit + 1 s for programs that block (`wall time limit exceeded`); a compile gets `COMPILE_TIMEOUT` (30 s) of judged time and 2 × that + 1 s of wall time, shared across its compile commands (`Compilation timed out`). A run past its limit is TLE whatever ended it. nsjail's `rlimit_cpu` and `time_limit` are backstops a second above the wall limit (at least 2× the limit); a watchdog error, or an nsjail that hangs, kills the whole jail and fails the job |
| Memory / MLE | executor polls the jail cgroup's usage and kills past the limit (gVisor accounts memory but does not enforce it) |
| Processes / fork bombs | cgroup `pids.max` + `rlimit_nproc` |
| Output / disk | output cap + `rlimit_fsize`; a jail's `/tmp` counts against its memory |
| rlimits | every one set per phase; a 64 MB run-phase stack in every language (Java, Go, JavaScript and Python size theirs to match), so deep recursion works and is the same everywhere |
| Syscalls (user code) | seccomp allowlist `sandbox/run.kafel`: unlisted → `ENOSYS`, dangerous (ptrace, mount, unshare, bpf, ...) → killed, threads only (`fork` → `EAGAIN`), no sockets, `ioctl` allowlist on all 64 bits |
| Syscalls (compiler) | `sandbox/compile.kafel`: the same, plus process creation (never new namespaces) for `cc1`/`as`/`ld` |

**The clock connection carries no authority.** The consumer only answers
empty lines with a number it reads on the host. Anything else closes the
connection, and the consumer never runs or parses what the executor sends. A
reading tells the executor nothing it didn't have already: its own CPU time. A
compromised executor could ask for readings as fast as it likes. Each one
costs its slot's clock process a few reads in `/proc` and `/sys`, and a
compromised executor already decides its own verdicts. The consumer refuses
to serve a slot whose cgroup it can't read.

**Biggest fix over worker1:** worker1 compiled on the host, so a submission's
`#include "/host/path"` leaked file contents through compiler diagnostics.
worker2 compiles inside `compile.cfg` — the host FS simply isn't present, so
`#include "/etc/shadow"` fails with "No such file or directory". Compile bombs
are bounded by the compile jail's cgroup too.

`clone3` returns `ENOSYS`, so glibc falls back to `clone`, whose flags seccomp
can check: namespace flags are refused in both phases. After a base-image,
toolchain or gVisor upgrade, re-run `tools/profile_syscalls.py` and review the
syscalls it lists as not named by a policy. Re-run `tools/measure_rlimit_as.py`
too, and before raising a memory limit: `rlimit_as` in `run.cfg` must stay above
the largest value it prints.

### Redis credentials

Assume a jail escape eventually happens: whatever Redis login sits on the
worker host is then the attacker's. In prod, give the worker a dedicated ACL
user limited to its 3 keys and the commands it uses (Redis 7+; on Redis 6 use
plain `~` for all three keys), and set `REDIS_USERNAME=worker`:

```
ACL SETUSER worker on >LONG_RANDOM_PASSWORD resetkeys resetchannels \
  %RW~stream:pending-submissions %W~stream:execution-results %W~executor:nsjail:heartbeat \
  -@all +ping +xgroup|create +xreadgroup +xautoclaim +xclaim +xack +xdel +xadd +set +xpending +xlen
```

A stolen worker login can then only touch the job queue, write results and
the heartbeat. It cannot read results, touch other keys, `FLUSHALL`,
`CONFIG SET` or `EVAL`. Give the backend its own user and
`ACL SETUSER default off`. `tests/test_consumer.py` plays the backend and
uses suffixed keys, so run it with full-access credentials.

## Running

Jails run only in the executor, as root inside a `runsc` container; it refuses
to start anywhere else. The host needs Docker and gVisor with a runtime that
lets the executor create its socket in the mounted directory:

```bash
sudo runsc install --runtime=runsc-executor -- --platform=systrap --host-uds=create
sudo systemctl reload docker
```

`deploy/run-executor.sh <slot> <image>` starts slot N's executor container,
`executor-slotN`, or replaces it. It runs it with:

- `--runtime=runsc-executor` and `--network=none`: gVisor, and no network
  interface but loopback (ADR-0001).
- `--cap-add=SYS_ADMIN`: gVisor's capability, not the host's. It lets the
  executor mount each job's workspace; without it the executor refuses to start.
- `--cpuset-cpus=$SLOT_CPU`, the slot's CPU, and `-e JAIL_UID=6100N`, the
  slot's own host uid for its jails.
- `-v /run/codinglemons/slotN:/run/executor`: its socket directory, 0750 and
  the consumer's (`deploy/tmpfiles.conf`). The socket is
  `/run/codinglemons/slotN/executor.sock`.
- `--restart=unless-stopped`: an executor that crashes, or that its progress
  timer stops, comes back by itself, and so does every executor after a reboot.
- `--memory=2g`, and no swap: a backstop for the VM's Redis. Past it Docker
  kills the whole executor container, not one jail, so it sits above the most
  a legitimate job takes: 1154 MiB for a CALIBRATE jail at its 1024 MB limit
  (dev box). Seam A runs every executor container under it, and `TestCpp`
  checks that such a jail fits.
- `--log-driver=local`: rotated, at most 100 MB, read with `docker logs`. The
  executor's logs stay on the VM; the consumer's go to Loki.
- `--env-file /etc/codinglemons/executor-slotN.env`: the slot's settings,
  which every deploy reads and none changes. `SLOT_CPU`, and the executor
  settings below, `SPEED_BASELINE_MS` among them. The script refuses to start
  an executor without `SPEED_BASELINE_MS` unless `NO_SPEED_BASELINE=1`, which is
  only for measuring the baseline in the first place.

On a dev box, with your own user standing in for the consumer:

```bash
docker build -t codinglemons-executor .
sudo install -d -m 0750 -o "$USER" /run/codinglemons/slot1
sudo install -d /etc/codinglemons && echo SLOT_CPU=1 | sudo tee /etc/codinglemons/executor-slot1.env
NO_SPEED_BASELINE=1 deploy/run-executor.sh 1 codinglemons-executor
```

A worker runs one slot by default, on a whole physical core with nothing else
on it (ADR-0006). On a VM with two hardware threads per core, the slot runs on
one thread and `isolcpus` keeps everything else off both threads of that core
(the VM runbook, section 5). A second slot (`executor-slot2`, its own whole
core, `JAIL_UID=61002`, socket directory `slot2`) is allowed only when both hold:

- `tests/test_slots.py` passes on that machine, with `SLOT_CPUS` set to the two
  slots' CPUs: running both slots at once takes at most 1.05× the wall time of
  one alone.
- `tools/measure_clock_parse.py` on that machine shows the host clock's slowest
  reading under 100 ms while the consumer parses the largest response (ticket 31,
  the VM runbook's section 7). With two slots, one slot's large result is parsed
  while the other slot's job reads its clock.

The second slot is then `deploy/run-executor.sh 2 <image>`, with its own
`executor-slot2.env`, and its socket added to `EXECUTOR_SOCKETS`.

The executor's settings are its container's environment variables (`config.py`),
set in its slot's settings file. Among them, the overshoot: `OVERSHOOT_PERCENT` (default
10) and `OVERSHOOT_MIN_MS` (default 50) let a `RUN_CODE` or `SUBMIT_CODE` run go
that far past its time limit, the larger of the two. A test case that ends in
between runs again, at most twice. CALIBRATE has none.

Each executor runs its full self-test (`selftest.py`: containment, a smoke job
per language and the timing checks) at startup, and again every
`SELF_TEST_INTERVAL_S` (default 600) until it passes. After that only the timing
checks run, every `SELF_TEST_INTERVAL_S`: the rest proves what can change only
when the container restarts. The timing checks time a fixed CPU loop of about
300 ms ten times in a run jail (ADR-0006), and the executor is not ready while
one fails. Its `ready` report shows the numbers under `timing`. A run that loses
the host clock goes again as soon as the clock is back, not an interval later.

- `timing_spread`: the median judged time is within `TIMING_SPREAD_PERCENT`
  (default 5) of the fastest.
- `speed_baseline`: the median is within `SPEED_BASELINE_PERCENT` (default 5)
  of `SPEED_BASELINE_MS`, faster or slower. Set `SPEED_BASELINE_MS` to the
  `timing.median_ms` the worker reports before its problems are calibrated.
  After a hardware change, record it again, then re-calibrate every problem.
  Unset, the check is not applicable, as in local dev and the tests.
- `dedicated_core`: the median wall time, less an empty jail's run beside
  it, is at most `DEDICATED_CORE_RATIO` (default 1.5) × the median judged
  time. Anything else running on the slot's core fails it, since the judged
  time ignores waiting for the core.

The consumer runs on the host from the venv, with `EXECUTOR_SOCKETS` listing
one executor socket per slot. It sends work only to slots whose executor
reports ready (each takes 1–2 minutes to self-test after starting) and keeps
the heartbeat alive only while at least one does:

```bash
python3 -m venv .venv && .venv/bin/pip install -r requirements.txt
cp .env.example .env.dev    # Redis + EXECUTOR_SOCKETS
.venv/bin/python main.py --env dev
```

On the VM it runs under its systemd unit instead (Deploying, below).

The consumer logs JSON lines on stdout (`time`, `level`, `logger`, `message`,
`job_id` on a job's line, `exception` with a traceback) and serves Prometheus
metrics on `127.0.0.1:METRICS_PORT` (default 9464), all prefixed
`codinglemons_worker_`:

| Series | Labels | |
|---|---|---|
| `jobs_total` | language, task, status, verdict | results published: `status` as published (`COMPLETED`, or `FAILED` for a worker failure), `verdict` the report's `status_code` (none for `FAILED`); language and task `unknown` for a malformed entry |
| `job_duration_seconds` | language, task | histogram: from handing a job to its executor to its answer |
| `compile_duration_seconds` | language | histogram: the compile phase's wall time, as the executor reports it |
| `slots`, `slots_busy` | | slots, and those holding a job |
| `slot_ready` | slot | 1 while the slot gets work |
| `self_test_check_status` | slot, check | the slot's latest self-test: 1 passed, 0 failed, -1 not applicable; none while its executor doesn't answer |
| `stream_length`, `stream_pending` | | the submission stream's entries not yet acked, and its group's pending list |
| `redis_errors_total` | | Redis commands that failed |

On the VM, Grafana Alloy (`monitoring/config.alloy`) scrapes them and the VM's
own metrics into Grafana Cloud, and ships the consumer's journal to Loki.
`monitoring/alerts.yml` alerts when a slot has not been ready for 20 minutes or
its series is gone (the VM runbook, section 8).

## Deploying

The executor image is built off the VM, so that building the toolchains never
competes with Redis for the VM's memory. It is pushed to Oracle's container
registry (OCIR) under its commit's tag, and the VM pulls it and runs the
consumer from a checkout of the same commit.

**Build and push**, on any machine with Docker, from the commit to deploy. Once
before: a private OCIR repository, and `docker login <region>.ocir.io` as
`<namespace>/<user name>` with an auth token.

```bash
EXECUTOR_REPO=<region>.ocir.io/<namespace>/codinglemons-executor deploy/push-image.sh
```

It builds `git archive HEAD` (a clean checkout of the commit, never the working
tree) for `linux/amd64`, and tags it with the commit. It refuses a tag that is
already in the registry, so the image a commit names never changes. A machine
whose Docker bridge can't resolve names adds `--network=host`. Every toolchain
is pinned, Ubuntu's packages by an archive snapshot (the Dockerfile's base
stage): when Ubuntu's snapshot service is down, a build without those layers in
its cache fails and pushes nothing, and the VM keeps running its image.

**The VM, once.** The VM runbook (`.scratch/gvisor-executor/issues/vm-runbook.md`,
sections 5 and 6) has every step and its checks:

- A system user `codinglemons` that owns nothing, can't log in and isn't in the
  `docker` group. The consumer runs as it.
- The checkout at `/opt/codinglemons/worker2`, with its venv, owned by the user
  who deploys. Its `.env.prod`, group `codinglemons` and mode 0640, is the one
  place the Redis credentials live.
- `deploy/tmpfiles.conf` as `/etc/tmpfiles.d/codinglemons.conf`, and
  `/etc/codinglemons/executor-slotN.env` for each slot.
- `deploy/codinglemons-consumer.service` in `/etc/systemd/system`, enabled. It
  restarts the consumer whenever it exits, and gives a stop 20 minutes to drain.
  A job still running then is killed and delivered again.

**Each deploy**, from the checkout, with `EXECUTOR_REPO` set as for the push:

```bash
sudo systemctl stop codinglemons-consumer      # stops reading and drains the jobs in flight
git fetch && git checkout <commit>
.venv/bin/pip install -r requirements.txt
deploy/run-executor.sh 1 "$EXECUTOR_REPO:$(git rev-parse HEAD)"     # and 2, with a second slot
sudo systemctl start codinglemons-consumer
```

If the unit or `tmpfiles.conf` changed, copy them in again first, then run
`sudo systemctl daemon-reload`. Each executor is ready 1–2 minutes later, after
its self-test, and the heartbeat resumes with the first. `run-executor.sh`
removes the repository's other images once no container runs them: each takes
about 2.2 GB of the VM's disk. A rollback pulls its image again.

**A reboot** needs no one. systemd-tmpfiles makes the socket directories again,
Docker's restart policy starts the executor containers, and systemd starts the
consumer, which retries until Redis answers. Once the consumer serves their host
clock, the executors self-test, and the heartbeat resumes with the first ready
one. At shutdown the consumer stops before Docker and Redis, so it drains first.

## Tests

The tests drive the worker only through two seams, and check only what an
outside party sees:

- **Seam A, the executor's socket**: a real executor container under `runsc`,
  sent `run_job` and `ready` (`tests/executor_harness.py`). Verdicts in every
  language, containment, checker modes, the answer file, CALIBRATE, the
  self-test, timing fairness across two slots and a hung executor. It builds the
  image from the checkout, unless `EXECUTOR_IMAGE` names one to run as it is. On
  the VM it names the image pulled from OCIR, so the VM never builds one.
- **Seam B, the Redis contract**: the consumer against real Redis, playing the
  backend on suffixed keys, with stub executors that answer as each test says
  (`tests/stub_executor.py`). Reads only for free slots, the delivery limit, the
  heartbeat, at-least-once delivery, the result envelope, metrics, logs and drain.

A few tests reach past the seams where no seam can show what they check (the
spec's "Testing Decisions"): the scripted-sandbox tests and `tests/test_host_clock.py`
below, and the parts of Seam A that stop nsjail or pause a container.

```bash
# fast, no Redis, no containers (test_host_clock parses a 256 MiB response: about 1.5 GB of memory)
.venv/bin/python -m unittest tests.test_contract tests.test_read_loop tests.test_host_clock tests.test_overshoot tests.test_compile_budget

# Seam B: the consumer against real Redis (.env.dev) and stub executors
.venv/bin/python -m unittest tests.test_consumer

# Seam A: builds the image, starts an executor under runsc-executor, talks to its socket,
# and serves it the host clock with the consumer's code
.venv/bin/python -m unittest tests.test_executor tests.test_adversarial tests.test_selftest

# Seam A, two slots pinned to CPUs 1 and 2: whether a second slot is allowed
.venv/bin/python -m unittest tests.test_slots

# Seam A with a real consumer (Redis as for Seam B): a hung executor
.venv/bin/python -m unittest tests.test_hang
```

Every executor runs its full self-test (`selftest.py`, with the probe in
`probe/probe.go`) before it takes work, so each Seam A container takes 1–2 minutes
to become ready. `tests/test_selftest.py` reads the report back through `ready`:
on a healthy executor, one with a CPU hog on its core, ones with a speed
baseline at, half and double the measured median, and ones with a weakened
policy or a missing toolchain.

The harness passes `TIMING_SPREAD_PERCENT` on to every executor when it is set.
A dev box too noisy for the 5% default runs Seam A with a looser one, for
example `TIMING_SPREAD_PERCENT=20` on the VirtualBox dev box, whose median ran
2–15% above its fastest. The VM runs it at the default. `SLOT_CPUS` (default
`1,2`, slot 1's first) sets the CPUs Seam A pins its executors to; on the VM it
names the slots' hardware threads (runbook section 5).

`tests/test_hang.py` hangs an executor from outside its code. It freezes the
container with `docker pause` mid-job, against a real consumer. And it swaps
nsjail's log for a FIFO mid-jail, so the executor's own read of the log blocks
its event loop.

`tests/verdict_matrix.py` drives the judge in-process and is parked.
`tests/test_adversarial.py` covers containment through Seam A: seccomp in both
phases, what each jail can see (host files, `/proc`, `/usr`, devices, the
environment), writes outside `/tmp`, the network, setuid, disk fill, fork bombs,
the compile-time file-read hole, the workspace cap, and leftovers between jobs.
