"""
Redis transport — the single owner of every Redis interaction.

Collects what worker1 spread across its consumer and dispatcher into one
cohesive object so the consumer deals in requests/results, not Redis verbs.

Delivery semantics (worker1's, plus the delivery limit):
  * At-least-once: an entry is XACK+XDEL'd only after its result is published.
    A crash mid-job leaves it in the group PEL; XAUTOCLAIM redelivers it after
    autoclaim_min_idle_ms. `touch()` resets that idle clock for long in-flight
    jobs so they aren't duplicated onto another worker.
  * An entry reclaimed for its MAX_DELIVERIES-th time is rejected ("retries
    exhausted") instead of run, so a job that keeps crashing can't loop forever.
  * Result delivery to the backend is its own group's concern — an entry it
    reads but never ACKs stays in its PEL and redelivers.

All methods here are synchronous (thin Redis calls). The consumer runs the
blocking ones (consume, publish) in a thread to keep the event loop free.

Every Redis command that fails is counted in codinglemons_worker_redis_errors_total
(ticket 17), whoever catches the error.
"""
import json
import logging
import time
from typing import List, Optional, Tuple

from prometheus_client import Counter
from redis import Redis
from redis.exceptions import RedisError, ResponseError

from config import RedisConfig
from models import (
    ExecutionRequest,
    RejectedEntry,
    parse_job_message,
    result_payload,
)

logger = logging.getLogger(__name__)

MAX_DELIVERIES = 3

REDIS_ERRORS = Counter("codinglemons_worker_redis_errors", "Redis commands that failed")


class _CountingRedis(Redis):
    """A Redis client that counts each command that fails, but not the BUSYGROUP that ensure_group expects."""

    def execute_command(self, *args, **options):
        try:
            return super().execute_command(*args, **options)
        except RedisError as e:
            if not str(e).startswith("BUSYGROUP"):
                REDIS_ERRORS.inc()
            raise


class RedisTransport:
    def __init__(self, config: RedisConfig):
        self.config = config
        self.client = _CountingRedis(
            host=config.host,
            port=config.port,
            username=config.username or None,
            password=config.password or None,
            decode_responses=True,
            # Above XREADGROUP's BLOCK: redis-py 8 defaults to 5 s, which races
            # a 5 s block, and its retries then stall the loop for a minute.
            socket_timeout=config.block_ms / 1000 + 5,
        )
        self._reclaim_cursor = "0-0"

    # ---- startup ------------------------------------------------------------

    def ensure_group(self) -> None:
        """Idempotently create the consumer group (MKSTREAM). BUSYGROUP = already there."""
        try:
            self.client.xgroup_create(
                name=self.config.stream_key,
                groupname=self.config.consumer_group,
                id="$",
                mkstream=True,
            )
            logger.info("Created consumer group '%s' on '%s'",
                        self.config.consumer_group, self.config.stream_key)
        except ResponseError as e:
            if "BUSYGROUP" not in str(e):
                raise

    # ---- receive ------------------------------------------------------------

    def consume(self, max_entries: int) -> Tuple[List[ExecutionRequest], List[RejectedEntry]]:
        """
        Next batch, at most max_entries (must be >= 1): jobs to run, and entries
        to publish as FAILED and ack (malformed, or retries exhausted).
        Reclaimed (crashed-worker) entries first, else a blocking read for
        fresh ones. BLOCKS up to block_ms — run off-loop.
        """
        entries = self._reclaim(max_entries)
        exhausted = {}
        if entries:
            logger.info("Reclaimed %d pending entry(ies) via XAUTOCLAIM", len(entries))
            # Only a reclaim redelivers: XREADGROUP '>' is always a first delivery.
            deliveries = {stream_id: self._deliveries(stream_id) for stream_id, _ in entries}
            exhausted = {stream_id: n for stream_id, n in deliveries.items() if n >= MAX_DELIVERIES}
        else:
            entries = self._read_new(max_entries)
            if entries:
                logger.info("Received %d new entry(ies) via XREADGROUP", len(entries))
        return self._build(entries, exhausted)

    def _deliveries(self, stream_id: str) -> int:
        """How many times the group has delivered this pending entry (touch's JUSTID claims don't count)."""
        pending = self.client.xpending_range(self.config.stream_key, self.config.consumer_group,
                                             min=stream_id, max=stream_id, count=1)
        return pending[0]["times_delivered"] if pending else 1

    def _reclaim(self, count: int) -> List[Tuple[str, dict]]:
        try:
            result = self.client.xautoclaim(
                name=self.config.stream_key,
                groupname=self.config.consumer_group,
                consumername=self.config.consumer_name,
                min_idle_time=self.config.autoclaim_min_idle_ms,
                start_id=self._reclaim_cursor,
                count=count,
            )
        except ResponseError as e:
            if "NOGROUP" in str(e):
                logger.warning("Consumer group missing; recreating")
                self.ensure_group()
                return []
            raise
        # redis-py returns [next_cursor, claimed_entries, deleted_ids]. Each call
        # scans only COUNT x 10 pending entries, so resume where this one stopped.
        if result:
            self._reclaim_cursor = result[0]
        return (result[1] if result and len(result) >= 2 else []) or []

    def _read_new(self, count: int) -> List[Tuple[str, dict]]:
        try:
            response = self.client.xreadgroup(
                groupname=self.config.consumer_group,
                consumername=self.config.consumer_name,
                streams={self.config.stream_key: ">"},
                count=count,
                block=self.config.block_ms,
            )
        except ResponseError as e:
            if "NOGROUP" in str(e):
                logger.warning("Consumer group missing; recreating")
                self.ensure_group()
                return []
            raise
        if not response:
            return []
        _, entries = response[0]           # single stream requested
        return entries or []

    def _build(self, entries, exhausted) -> Tuple[List[ExecutionRequest], List[RejectedEntry]]:
        requests, rejected = [], []
        for stream_id, fields in entries:
            body = fields.get("body", "")
            try:
                job = parse_job_message(body=body, stream_id=stream_id)
            except (KeyError, ValueError, TypeError) as e:
                job_id = self._extract_job_id(body)
                logger.error("[%s] Malformed entry (stream_id=%s): %s", job_id or "unknown", stream_id, e)
                rejected.append(RejectedEntry(stream_id=stream_id, job_id=job_id, error=f"malformed job: {e}"))
                continue
            if stream_id in exhausted:
                logger.error("[%s] Retries exhausted: delivery %d (stream_id=%s)",
                             job.job_id, exhausted[stream_id], stream_id)
                rejected.append(RejectedEntry(stream_id=stream_id, job_id=job.job_id, error="retries exhausted",
                                              language=job.language, task=job.task))
                continue
            requests.append(job)
        return requests, rejected

    @staticmethod
    def _extract_job_id(body: str) -> Optional[str]:
        try:
            return json.loads(body).get("jobId")
        except Exception:
            return None

    def backlog(self) -> Tuple[int, int]:
        """The submission stream's length, every entry not yet acked, and its group's pending-list size."""
        return (self.client.xlen(self.config.stream_key),
                self.client.xpending(self.config.stream_key, self.config.consumer_group)["pending"])

    # ---- in-flight keep-alive ----------------------------------------------

    def touch(self, stream_id: str, job_id: str = "") -> None:
        """
        Reset an in-flight entry's idle clock (XCLAIM min_idle=0 back to self,
        JUSTID). Keeps a legitimately long job from looking abandoned. Best
        effort — a failure at worst means a possible duplicate, never a lost job.
        """
        if not stream_id:
            return
        try:
            self.client.xclaim(
                self.config.stream_key, self.config.consumer_group,
                self.config.consumer_name, min_idle_time=0,
                message_ids=[stream_id], justid=True,
            )
        except Exception as e:
            logger.warning("[%s] touch(%s) failed: %s", job_id or "unknown", stream_id, e)

    # ---- liveness -----------------------------------------------------------

    def beat(self) -> None:
        """
        Refresh the shared liveness key (SET ... EX). Value = this consumer's
        name (operator breadcrumb; backend only checks existence). Never DEL'd:
        the key is shared, deleting it would declare other live workers dead.
        """
        self.client.set(self.config.heartbeat_key, self.config.consumer_name,
                        ex=self.config.heartbeat_ttl)

    # ---- acknowledge --------------------------------------------------------

    def ack(self, stream_id: str, job_id: str = "") -> None:
        """XACK (drop from PEL) + XDEL (free the entry body). Skipping it => redelivery."""
        if not stream_id:
            logger.warning("[%s] No stream_id — cannot ack", job_id or "unknown")
            return
        try:
            self.client.xack(self.config.stream_key, self.config.consumer_group, stream_id)
            self.client.xdel(self.config.stream_key, stream_id)
        except Exception as e:
            logger.error("[%s] ack failed (stream_id=%s): %s", job_id or "unknown", stream_id, e)

    # ---- publish result -----------------------------------------------------

    def publish(self, job_id: str, status: str, report_json: Optional[str] = None,
                error: Optional[str] = None) -> None:
        """
        XADD one result entry (single `body` field). Retries 3x, then RAISES so
        the caller skips the submission ack and XAUTOCLAIM redelivers it. BLOCKS
        on retry sleeps — run off-loop.
        """
        body = result_payload(job_id, status, report_json, error)
        maxlen = self.config.result_stream_maxlen or None
        attempts = 3
        for attempt in range(1, attempts + 1):
            try:
                self.client.xadd(self.config.result_stream_key, {"body": body},
                                 maxlen=maxlen, approximate=True)
                return
            except Exception as e:
                logger.warning("[%s] result push %d/%d failed: %s", job_id, attempt, attempts, e)
                if attempt < attempts:
                    time.sleep(attempt)    # 1s, 2s
        raise RuntimeError(f"[{job_id}] result push failed after {attempts} attempts — will redeliver")

    def close(self) -> None:
        try:
            self.client.close()
        except Exception:
            pass
