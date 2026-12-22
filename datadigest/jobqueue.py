"""A small reliable job queue on Redis lists.

    <queue>             pending jobs: LPUSH adds on the left, workers take from the right (FIFO)
    <queue>:processing  jobs a worker has taken but not finished
    <queue>:taken       hash job -> unix time it was taken, refreshed while the worker is busy
    <queue>:owner       hash job -> which take of it is current (only that one may ack)
    <queue>:attempts    hash job -> how many times it has been taken
    <queue>:dead        jobs that were taken max_attempts times and never finished

Taking a job is one atomic BLMOVE from the queue to the processing list, so a job is
never in neither place. When the handler returns, the worker acks it (removes it from
processing). If the worker dies first, the job stays in processing; requeue_stale()
moves it back to the queue once it has been silent longer than the visibility timeout.
A busy worker calls heartbeat(), so a long job is not handed to a second worker.

That makes delivery *at least once*: a job can run twice (say the worker finished but
died before the ack). Handlers must be idempotent, and ours are: profiling or solving
again simply overwrites the previous result. RQ, Celery and SQS work the same way.
"""

from __future__ import annotations

import logging
import time
import uuid
from typing import NamedTuple

from redis import Redis

# How long dequeue() blocks on an empty queue, and how long the client waits for any reply.
# The second must be the larger one: the client's default (5 s) equals the block, so an idle
# worker saw a timeout instead of "no job" and backed off for up to 30 s before looking again.
BLOCK_SECONDS = 5
SOCKET_TIMEOUT_SECONDS = BLOCK_SECONDS + 10

log = logging.getLogger(__name__)


def connect(url: str) -> Redis:
    return Redis.from_url(
        url, decode_responses=True, socket_timeout=SOCKET_TIMEOUT_SECONDS, socket_connect_timeout=5
    )


class Job(NamedTuple):
    kind: str  # "dataset" (profile a file) or "optimization" (run a solver)
    id: uuid.UUID
    raw: str = ""  # the queue entry, needed to ack it
    attempts: int = 1
    token: str = ""  # identifies this take of the job


def _owners(queue: str) -> str:
    return f"{queue}:owner"


def _keys(queue: str) -> tuple[str, str, str, str]:
    return f"{queue}:processing", f"{queue}:taken", f"{queue}:attempts", f"{queue}:dead"


def parse(raw: str, attempts: int = 1) -> Job:
    kind, _, job_id = raw.rpartition(":")
    return Job(kind or "dataset", uuid.UUID(job_id), raw, attempts)  # bare ids were queued by older versions


def enqueue(redis: Redis, queue: str, job_id: uuid.UUID, kind: str = "dataset") -> None:
    redis.lpush(queue, f"{kind}:{job_id}")


def dequeue(redis: Redis, queue: str, timeout: int = BLOCK_SECONDS, now: float | None = None) -> Job | None:
    """Block up to `timeout` seconds for a job and move it to the processing list atomically."""
    processing, taken, attempts, _ = _keys(queue)
    raw = redis.blmove(queue, processing, timeout, "RIGHT", "LEFT")
    if raw is None:
        return None
    token = uuid.uuid4().hex
    pipe = redis.pipeline()
    pipe.hset(taken, raw, now if now is not None else time.time())
    pipe.hincrby(attempts, raw, 1)
    pipe.hset(_owners(queue), raw, token)
    _, tries, _ = pipe.execute()
    try:
        return parse(raw, int(tries))._replace(token=token)
    except ValueError:
        _bury(redis, queue, raw)  # not a job at all: retrying cannot help
        return None


def _bury(redis: Redis, queue: str, raw: str) -> None:
    processing, taken, attempts, dead = _keys(queue)
    log.error("moving unreadable queue entry %r to %s", raw, dead)
    pipe = redis.pipeline()
    pipe.lrem(processing, 1, raw)
    pipe.hdel(taken, raw)
    pipe.hdel(attempts, raw)
    pipe.hdel(_owners(queue), raw)
    pipe.lpush(dead, raw)
    pipe.execute()


def _is_current(redis: Redis, queue: str, job: Job) -> bool:
    owner = redis.hget(_owners(queue), job.raw)
    return owner is None or not job.token or owner == job.token


def heartbeat(redis: Redis, queue: str, job: Job, now: float | None = None) -> None:
    """Say the job is still being worked on."""
    if _is_current(redis, queue, job):
        redis.hset(_keys(queue)[1], job.raw, now if now is not None else time.time())


def ack(redis: Redis, queue: str, job: Job) -> None:
    """The job is finished (successfully or with a recorded error): forget it."""
    if not _is_current(redis, queue, job):
        return  # it was given to another worker meanwhile: that take is not ours to remove
    processing, taken, attempts, _ = _keys(queue)
    pipe = redis.pipeline()
    pipe.lrem(processing, 1, job.raw)
    pipe.hdel(taken, job.raw)
    pipe.hdel(attempts, job.raw)
    pipe.hdel(_owners(queue), job.raw)
    pipe.execute()


def requeue_stale(
    redis: Redis, queue: str, visibility_seconds: float, max_attempts: int, now: float | None = None
) -> tuple[list[Job], list[Job]]:
    """Give jobs whose worker vanished back to the queue; park repeat offenders in the dead list.

    Safe to run from every worker at once: LREM tells exactly one caller that it removed the entry.
    """
    processing, taken, attempts, dead = _keys(queue)
    now = now if now is not None else time.time()
    requeued, buried = [], []
    # A worker that died between taking a job and noting the time left no timestamp: start one now.
    for raw in redis.lrange(processing, 0, -1):
        redis.hsetnx(taken, raw, now)
    for raw, since in redis.hgetall(taken).items():
        if now - float(since) <= visibility_seconds:
            continue
        if not redis.lrem(processing, 1, raw):  # acked meanwhile, or another worker got here first
            redis.hdel(taken, raw)
            continue
        redis.hdel(taken, raw)
        tries = int(redis.hget(attempts, raw) or 0)
        try:
            job = parse(raw, tries)
        except ValueError:
            _bury(redis, queue, raw)
            continue
        if tries >= max_attempts:
            redis.hdel(attempts, raw)
            redis.hdel(_owners(queue), raw)
            redis.lpush(dead, raw)
            buried.append(job)
        else:
            redis.rpush(queue, raw)  # right end: it is taken next, it has waited long enough
            requeued.append(job)
    return requeued, buried


def depth(redis: Redis, queue: str) -> int:
    return redis.llen(queue)


def stats(redis: Redis, queue: str) -> dict[str, int]:
    processing, _, _, dead = _keys(queue)
    pipe = redis.pipeline()
    pipe.llen(queue)
    pipe.llen(processing)
    pipe.llen(dead)
    pending, in_flight, dead_count = pipe.execute()
    return {"pending": pending, "in_flight": in_flight, "dead": dead_count}
