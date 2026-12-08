"""通过真实 Redis 运行并排干隔离队列中的 ARQ worker。"""

from __future__ import annotations

import asyncio
import contextlib
from collections.abc import AsyncIterator
from uuid import uuid4

import pytest
from arq import ArqRedis, create_pool
from arq.connections import RedisSettings
from arq.worker import Worker

from comet_rag.infrastructure.task_execution.arq import ArqExecutor, run_task


#: 每个用例一条独立队列。共用队列时，上一个用例遗留的 job 会在下一个用例里
#: 被消费，症状是"偶发的、与本用例无关的失败"——那类问题排查成本极高。
def _fresh_queue() -> str:
    return f"comet:test:{uuid4().hex[:8]}"


@pytest.fixture
async def pool(redis_url: str) -> AsyncIterator[ArqRedis]:
    p = await create_pool(RedisSettings.from_dsn(redis_url))
    try:
        yield p
    finally:
        await p.aclose()


def _make_worker(
    pool: ArqRedis, queue: str, executor: ArqExecutor, *, max_jobs: int
) -> Worker:
    return Worker(
        functions=[run_task],
        redis_pool=pool,
        queue_name=queue,
        max_jobs=max_jobs,
        # 默认 0.5s 会让每个用例都白等半秒；语义不受影响，只是轮询更勤
        poll_delay=0.02,
        handle_signals=False,  # 测试进程里抢信号会把 pytest 一起带走
        ctx={"executor": executor},
        # 重试归 TaskStore 管（attempts / max_attempts / 退避）。让 arq 也插一脚
        # 会出现"库里记 2 次、实际跑了 6 次"，两套计数谁也不对。
        retry_jobs=False,
        max_tries=1,
        keep_result=2,
        log_results=False,
    )


@contextlib.asynccontextmanager
async def _running(worker: Worker) -> AsyncIterator[Worker]:
    runner = asyncio.create_task(worker.async_run())
    try:
        yield worker
    finally:
        runner.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await runner
        # main 被取消不会带走已经起飞的 job 协程，得单独收
        for job in list(worker.tasks.values()):
            job.cancel()
        if worker.tasks:
            await asyncio.gather(*worker.tasks.values(), return_exceptions=True)
