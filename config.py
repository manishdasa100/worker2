"""
Typed configuration for the worker2 service.

All settings come from environment variables (optionally seeded from an
`.env[.name]` file). Env var names are kept identical to worker1 so existing
`.env` files carry over unchanged; the only additions are the COMPILE_*
knobs for sandboxed compilation (worker2 compiles inside the jail, not on
the host).

Grouped into four dataclasses:
    RedisConfig     — stream transport + liveness heartbeat (the backend contract)
    SandboxConfig   — nsjail binary, the run/compile jail profiles, the slot's jail uid
    ExecutionConfig — limits, fairness caps, calibration, compile budgets
    WorkerConfig    — top-level container, plus the consumer's executor sockets

The consumer reads RedisConfig and EXECUTOR_SOCKETS; the executor reads
SandboxConfig and ExecutionConfig from its container's environment.
"""
import os
import socket
from dataclasses import dataclass, field
from typing import List, Optional



# ---------------------------------------------------------------------------
# Redis — the backend contract. Do not rename keys/streams: the backend
# produces to stream_key, consumes from result_stream_key, and gates
# enqueues on heartbeat_key. All three are a fixed contract.
# ---------------------------------------------------------------------------
@dataclass
class RedisConfig:
    host: str = ""
    port: int = 6379
    username: str = ""                    # Redis ACL user; blank -> "default"
    password: str = ""

    # Inbound submissions (backend XADDs, worker consumes via a group)
    stream_key: str = "stream:pending-submissions"
    consumer_group: str = "workers"
    consumer_name: str = ""               # Blank -> "<hostname>:<pid>"
    block_ms: int = 5000                  # XREADGROUP BLOCK timeout
    autoclaim_min_idle_ms: int = 60000    # Reclaim entries idle longer than this

    # Outbound results (worker XADDs, backend consumes via its own group)
    result_stream_key: str = "stream:execution-results"
    result_stream_maxlen: int = 10000     # Producer-side backstop; 0 = unbounded

    # Liveness: the backend only enqueues while this key EXISTS. One key
    # shared by all workers; any live worker keeps it alive. TTL spans two
    # beat cycles so a slow cycle doesn't lapse it. Never DEL'd on shutdown.
    heartbeat_key: str = "executor:nsjail:heartbeat"
    heartbeat_interval: int = 10
    heartbeat_ttl: int = 30


@dataclass
class SandboxConfig:
    """nsjail binary + the two jail profiles (runtime, compile)."""
    nsjail_path: str = ""
    run_config_path: str = ""             # Jail profile for running user code
    compile_config_path: str = ""         # Jail profile for the compiler
    jail_uid: int = 61001                 # This slot's host uid (>= 61000, owns nothing) jails map to


@dataclass
class ExecutionConfig:
    default_time_limit_ms: int = 5000     # Max CPU-ms budget per test case (a job over it fails)
    default_memory_limit: int = 128       # Max MB budget per sandbox (a job over it fails)
    max_output_bytes: int = 262144        # 256 KB output cap
    max_output_lines: int = 5000
    max_testcases: int = 50               # Worker backstop on job duration
    # Payload caps, from judgebox's. A job over any of them is a worker failure.
    max_user_code_bytes: int = 256 * 1024
    max_driver_code_bytes: int = 256 * 1024
    max_input_bytes: int = 16 * 1024 * 1024        # one test case's input
    max_total_input_bytes: int = 48 * 1024 * 1024  # every test case's input plus expected output
    # RUN_CODE and SUBMIT_CODE: the watchdog lets a run go this far past its enforced
    # limit, and a test case that ends in between runs again (ticket 23).
    overshoot_percent: float = 10
    overshoot_min_ms: int = 50
    # The timing self-test (ticket 24). The speed baseline is the benchmark's median judged
    # time when this worker's problems were calibrated; None leaves it unchecked.
    speed_baseline_ms: Optional[int] = None
    speed_baseline_percent: float = 5     # how far the median may drift from it, either way
    timing_spread_percent: float = 5      # how far the median may sit above the fastest run
    # The most its median wall time may be of its median judged time, the wall less an empty
    # jail's: more means something else ran on the slot's core. Dev box: 1.1-1.3 alone,
    # 2.3-2.7 with a hog on the core (ticket 24).
    dedicated_core_ratio: float = 1.5
    # The executor exits when a job or self-test goes this long between two jails (ticket 28).
    between_jails_timeout_s: int = 30

    # --- Sandboxed compilation (NEW in worker2) ---
    # The compiler runs inside a jail with only the toolchain + code dir
    # visible and no network, so a malicious source can't read host files at
    # compile time or exhaust host RAM. These bound its jails.
    # Seconds of judged time (host clock) for the whole compile phase, all its compile
    # commands together; its wall limit is 2 x that + 1 s. At least 3x the slowest
    # compile (tools/measure_compiles.py).
    compile_timeout: int = 30
    compile_memory_limit: int = 768       # MB for the compile jail (rustc/javac are hungry)

    # --- CALIBRATE task ---
    calibration_runs: int = 5
    calibration_time_limit: int = 30      # Per-run CPU-seconds cap
    calibration_memory_limit: int = 1024  # Per-run memory cap (MB)
    calibration_time_margin: float = 3.0
    calibration_time_floor_ms: int = 500
    calibration_memory_margin: float = 2.0
    calibration_memory_floor_mb: int = 64


@dataclass
class WorkerConfig:
    redis: RedisConfig = field(default_factory=RedisConfig)
    sandbox: SandboxConfig = field(default_factory=SandboxConfig)
    execution: ExecutionConfig = field(default_factory=ExecutionConfig)
    max_consecutive_errors: int = 5       # Shut down after this many back-to-back loop errors
    # A busy slot whose executor misses this many `ready` checks in a row is failed, and its
    # job left for redelivery: a live executor answers `ready` during a job (ticket 28).
    missed_ready_checks: int = 3
    # Consumer: one executor socket per slot; the slot count is their number.
    executor_sockets: List[str] = field(default_factory=lambda: ["/run/codinglemons/slot1/executor.sock"])
    # The consumer's Prometheus metrics, on 127.0.0.1 only: Alloy scrapes them on the same VM (ticket 17).
    metrics_port: int = 9464


def _int(name: str, default: int) -> int:
    return int(os.environ.get(name, default))


def _float(name: str, default: float) -> float:
    return float(os.environ.get(name, default))


def load_config(env_file: Optional[str]) -> WorkerConfig:
    """
    Build a WorkerConfig from an env file + os.environ (real env wins).

    Env var names match worker1, plus:
        COMPILE_TIMEOUT, COMPILE_MEMORY_LIMIT  — sandboxed-compile budgets
        NSJAIL_RUN_CONFIG_PATH                 — runtime jail profile
        NSJAIL_COMPILE_CONFIG_PATH             — compile jail profile
        JAIL_UID                               — the slot's host uid jails run as
        OVERSHOOT_PERCENT, OVERSHOOT_MIN_MS    — the overshoot above a time limit
        SPEED_BASELINE_MS, SPEED_BASELINE_PERCENT, TIMING_SPREAD_PERCENT, DEDICATED_CORE_RATIO
                                               — the timing self-test's baseline and tolerances
        BETWEEN_JAILS_TIMEOUT_S                — the executor's progress timer between two jails
        MISSED_READY_CHECKS                    — the consumer's ready checks before it gives up a job
        METRICS_PORT                           — the consumer's metrics endpoint, on 127.0.0.1
    NSJAIL_CONFIG_PATH (worker1's single profile) is still accepted as a
    fallback for the run profile.

    env_file None reads os.environ alone: the executor image has no env file
    (and no python-dotenv).
    """
    if env_file is not None:
        if not os.path.isfile(env_file):
            raise SystemExit(
                f"[config] Required env file '{env_file}' not found. "
                f"Copy .env.example to {env_file} and fill in your values."
            )
        from dotenv import load_dotenv
        load_dotenv(env_file, override=False)

    c = WorkerConfig()

    # --- Redis ---
    r = c.redis
    r.host = os.environ.get("REDIS_HOST", r.host)
    r.port = _int("REDIS_PORT", r.port)
    r.username = os.environ.get("REDIS_USERNAME", r.username)
    r.password = os.environ.get("REDIS_PASSWORD", r.password)
    r.stream_key = os.environ.get("REDIS_STREAM_KEY", r.stream_key)
    r.consumer_group = os.environ.get("REDIS_CONSUMER_GROUP", r.consumer_group)
    r.consumer_name = os.environ.get("REDIS_CONSUMER_NAME", r.consumer_name)
    if not r.consumer_name:
        r.consumer_name = f"{socket.gethostname()}:{os.getpid()}"
    r.block_ms = _int("REDIS_BLOCK_MS", r.block_ms)
    r.autoclaim_min_idle_ms = _int("REDIS_AUTOCLAIM_MIN_IDLE_MS", r.autoclaim_min_idle_ms)
    r.result_stream_key = os.environ.get("REDIS_RESULT_STREAM_KEY", r.result_stream_key)
    r.result_stream_maxlen = _int("REDIS_RESULT_STREAM_MAXLEN", r.result_stream_maxlen)
    r.heartbeat_key = os.environ.get("REDIS_HEARTBEAT_KEY", r.heartbeat_key)
    r.heartbeat_interval = _int("REDIS_HEARTBEAT_INTERVAL", r.heartbeat_interval)
    r.heartbeat_ttl = _int("REDIS_HEARTBEAT_TTL", r.heartbeat_ttl)

    # --- Sandbox ---
    s = c.sandbox
    s.nsjail_path = os.environ.get("NSJAIL_PATH", s.nsjail_path)
    # Prefer the explicit run profile; fall back to worker1's NSJAIL_CONFIG_PATH.
    s.run_config_path = os.environ.get(
        "NSJAIL_RUN_CONFIG_PATH",
        os.environ.get("NSJAIL_CONFIG_PATH", s.run_config_path),
    )
    s.compile_config_path = os.environ.get("NSJAIL_COMPILE_CONFIG_PATH", s.compile_config_path)
    s.jail_uid = _int("JAIL_UID", s.jail_uid)
    if s.jail_uid < 61000:
        raise SystemExit(f"[config] JAIL_UID must be a dedicated uid >= 61000, got {s.jail_uid}")

    # --- Execution ---
    e = c.execution
    e.default_time_limit_ms = _int("DEFAULT_TIME_LIMIT_MS", e.default_time_limit_ms)
    e.default_memory_limit = _int("DEFAULT_MEMORY_LIMIT", e.default_memory_limit)
    e.max_output_bytes = _int("MAX_OUTPUT_BYTES", e.max_output_bytes)
    e.max_output_lines = _int("MAX_OUTPUT_LINES", e.max_output_lines)
    e.max_testcases = _int("MAX_TESTCASES", e.max_testcases)
    e.overshoot_percent = _float("OVERSHOOT_PERCENT", e.overshoot_percent)
    e.overshoot_min_ms = _int("OVERSHOOT_MIN_MS", e.overshoot_min_ms)
    # Below 0 the watchdog would kill a run under its limit. Up to the limit or 1 s, the
    # overshoot ends under nsjail's backstops (sandbox.py), at 2 x limit + 2 s or more.
    if not (0 <= e.overshoot_percent <= 100 and 0 <= e.overshoot_min_ms <= 1000):
        raise SystemExit(f"[config] OVERSHOOT_PERCENT must be 0..100 and OVERSHOOT_MIN_MS 0..1000, "
                         f"got {e.overshoot_percent} and {e.overshoot_min_ms}")
    baseline = os.environ.get("SPEED_BASELINE_MS", "").strip()
    e.speed_baseline_ms = int(baseline) if baseline else None
    e.speed_baseline_percent = _float("SPEED_BASELINE_PERCENT", e.speed_baseline_percent)
    e.timing_spread_percent = _float("TIMING_SPREAD_PERCENT", e.timing_spread_percent)
    e.dedicated_core_ratio = _float("DEDICATED_CORE_RATIO", e.dedicated_core_ratio)
    # Out of these bounds a timing check could never pass, or never fail: a typo, not a choice.
    if (e.speed_baseline_ms is not None and e.speed_baseline_ms <= 0) \
            or not (0 <= e.speed_baseline_percent <= 100 and 0 <= e.timing_spread_percent <= 100) \
            or not 1 <= e.dedicated_core_ratio <= 10:
        raise SystemExit(f"[config] SPEED_BASELINE_MS must be above 0, SPEED_BASELINE_PERCENT and "
                         f"TIMING_SPREAD_PERCENT 0..100 and DEDICATED_CORE_RATIO 1..10, got "
                         f"{e.speed_baseline_ms}, {e.speed_baseline_percent}, {e.timing_spread_percent} "
                         f"and {e.dedicated_core_ratio}")
    e.between_jails_timeout_s = _int("BETWEEN_JAILS_TIMEOUT_S", e.between_jails_timeout_s)
    # The code waits up to 10 s between two jails (a self-test probe outside a jail, a CALIBRATE
    # version command). Under that, the timer would restart a healthy executor, self-test and all.
    if e.between_jails_timeout_s < 20:
        raise SystemExit(f"[config] BETWEEN_JAILS_TIMEOUT_S must be at least 20, got {e.between_jails_timeout_s}")
    e.compile_timeout = _int("COMPILE_TIMEOUT", _int("COMPILATION_TIMEOUT", e.compile_timeout))
    e.compile_memory_limit = _int("COMPILE_MEMORY_LIMIT", e.compile_memory_limit)
    e.calibration_runs = _int("CALIBRATION_RUNS", e.calibration_runs)
    e.calibration_time_limit = _int("CALIBRATION_TIME_LIMIT", e.calibration_time_limit)
    e.calibration_memory_limit = _int("CALIBRATION_MEMORY_LIMIT", e.calibration_memory_limit)
    e.calibration_time_margin = _float("CALIBRATION_TIME_MARGIN", e.calibration_time_margin)
    e.calibration_time_floor_ms = _int("CALIBRATION_TIME_FLOOR_MS", e.calibration_time_floor_ms)
    e.calibration_memory_margin = _float("CALIBRATION_MEMORY_MARGIN", e.calibration_memory_margin)
    e.calibration_memory_floor_mb = _int("CALIBRATION_MEMORY_FLOOR_MB", e.calibration_memory_floor_mb)

    c.max_consecutive_errors = _int("MAX_CONSECUTIVE_ERRORS", c.max_consecutive_errors)
    c.missed_ready_checks = _int("MISSED_READY_CHECKS", c.missed_ready_checks)
    c.metrics_port = _int("METRICS_PORT", c.metrics_port)
    sockets = os.environ.get("EXECUTOR_SOCKETS")
    if sockets is not None:
        c.executor_sockets = [p.strip() for p in sockets.split(",") if p.strip()]
    return c
