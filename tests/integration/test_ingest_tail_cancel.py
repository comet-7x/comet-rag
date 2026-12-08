"""真实 ARQ 投递与任务存储，向量检索使用内存实现。"""

from __future__ import annotations

import asyncio
from unittest.mock import AsyncMock

import pytest
from arq import ArqRedis
from arq.jobs import Job

from comet_rag.engines.chunkers import ChunkDraft
from comet_rag.engines.pipelines import PipelineConfig, PipelineHooks
from comet_rag.infrastructure.persistence.sql import Database
from comet_rag.infrastructure.persistence.task_store.postgres import PostgresTaskStore
from comet_rag.infrastructure.persistence.vector_store.memory import InMemoryVectorStore
from comet_rag.infrastructure.task_execution.arq import ArqExecutor
from comet_rag.services.ingestion import (
    INGEST_KIND,
    IngestRunner,
    register_ingest_runner,
)
from comet_rag.services.knowledge_base import KnowledgeBaseService, KnowledgeBaseSpec
from comet_rag.tasks import Outcome, TaskContext, TaskService, TaskStatus
from comet_rag.tasks.runner import TaskCancelled, unregister
from tests.integration.arq_support import _fresh_queue, _make_worker, _running
from tests.integration.arq_support import pool as pool
from tests.unit.services.test_ingestion import (
    KB,
    STUB_TYPE,
    FakeEmbeddingModel,
    StubLoader,
    request,
)
from tests.unit.services.test_ingestion import calls as calls
from tests.unit.services.test_ingestion import kb_service as kb_service
from tests.unit.services.test_ingestion import loader as loader
from tests.unit.services.test_ingestion import model as model
from tests.unit.services.test_ingestion import source_file as source_file
from tests.unit.services.test_ingestion import store as store
from tests.unit.services.test_ingestion import stub_hooks as stub_hooks

pytestmark = pytest.mark.integration


@pytest.mark.parametrize(
    "phase",
    ["normal", "write", "delete", "unconfirmed", "lost-ack", "stalled", "new-claim"],
)
async def test_shrinking_ingest_owns_final_cleanup(
    phase: str,
    database: Database,
    postgres_dsn: str,
    pool: ArqRedis,
    store: InMemoryVectorStore,
    kb_service: KnowledgeBaseService,
    loader: StubLoader,
    model: FakeEmbeddingModel,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    tasks = PostgresTaskStore(database)
    await kb_service.create(KnowledgeBaseSpec(kb_id=KB))
    runner_task: asyncio.Task | None = None

    class ObservedRunner(IngestRunner):
        async def __call__(self, ctx: TaskContext) -> Outcome:
            nonlocal runner_task
            runner_task = asyncio.current_task()
            return await super().__call__(ctx)

    register_ingest_runner(
        ObservedRunner(
            embedding_model=model,
            vector_store=store,
            knowledge_base=kb_service,
            loader=loader,
            config=PipelineConfig(embed_batch_size=2),
        )
    )
    queue = _fresh_queue()
    producer = ArqExecutor(tasks, pool=pool, queue_name=queue)
    consumer = ArqExecutor(tasks, pool=pool, queue_name=queue)
    consumer._heartbeat_interval = 0.25
    svc = TaskService(tasks, producer)

    async def acknowledge(task_id: str) -> None:
        await Job(producer.job_id_for(task_id, 0), pool, _queue_name=queue).result(
            timeout=5, poll_delay=0.01
        )

    paused, release, observed = asyncio.Event(), asyncio.Event(), asyncio.Event()
    renew, upsert, delete = tasks._renew_lease, store.aupsert, store.adelete

    async def observe(*args, **kwargs):
        try:
            return await renew(*args, **kwargs)
        except TaskCancelled:
            observed.set()
            raise

    async def final_write(*args, **kwargs):
        if phase == "unconfirmed":
            raise ValueError("write failed before acknowledgement")
        result = await upsert(*args, **kwargs)
        if phase == "lost-ack":
            raise ValueError("backend failed to confirm the write")
        if phase in ("write", "new-claim", "stalled"):
            paused.set()
            await release.wait()
        return result

    async def cleanup(*args, **kwargs):
        if phase == "delete":
            paused.set()
            await release.wait()
        return await delete(*args, **kwargs)

    try:
        async with _running(_make_worker(pool, queue, consumer, max_jobs=2)):
            initial = await svc.submit(INGEST_KIND, request())
            await acknowledge(initial.task_id)
            assert await store.acount(KB) == 3

            @PipelineHooks.document_chunker(STUB_TYPE)
            def one(*args):
                return [ChunkDraft(text="v2-only", ordinal=0)]

            traced = AsyncMock(side_effect=cleanup)
            monkeypatch.setattr(store, "adelete", traced)
            monkeypatch.setattr(store, "aupsert", final_write)
            monkeypatch.setattr(tasks, "_renew_lease", observe)
            task = await svc.submit(INGEST_KIND, request())
            if phase == "stalled":
                monkeypatch.setattr(
                    "comet_rag.services.ingestion._TAIL_CLEANUP_TIMEOUT", 0.1
                )
            if phase in ("write", "delete", "stalled"):
                await asyncio.wait_for(paused.wait(), 5)
                assert await svc.cancel(task.task_id)
                await asyncio.wait_for(observed.wait(), 5)
                # 后台续租已经发出取消，而且取消已送达 runner 的协程。
                assert runner_task is not None
                async with asyncio.timeout(5):
                    while not runner_task.cancelling():
                        await asyncio.sleep(0)
            if phase == "delete":
                # 即使独立连接能读写任务表，换代也须等待已登记的外部删除结束。
                other_db = Database(postgres_dsn, pool_size=1, max_overflow=0)
                try:
                    other = PostgresTaskStore(other_db)
                    with pytest.raises(TimeoutError):
                        async with asyncio.timeout(0.25):
                            await other.transition(task.task_id, TaskStatus.CANCELLED)
                    assert (
                        await other.require(task.task_id)
                    ).status is TaskStatus.CANCELLING
                finally:
                    await other_db.aclose()
            if phase == "new-claim":
                await asyncio.wait_for(paused.wait(), 5)
                old = await tasks.require(task.task_id)
                await tasks.transition(task.task_id, TaskStatus.PENDING, attempts=0)
                await tasks.transition(
                    task.task_id,
                    TaskStatus.RUNNING,
                    worker_id=old.worker_id,
                    attempts=old.attempts,
                    context={"successor": True},
                )
            if phase != "stalled":
                release.set()
            await acknowledge(task.task_id)
            final = await tasks.require(task.task_id)
            hits = await store.asearch(KB, [1.0, 1.0, 1.0], top_k=10)
            texts = sorted(hit.text for hit in hits)
            if phase == "new-claim":
                assert final.status is TaskStatus.RUNNING and final.context == {
                    "successor": True
                }
                assert traced.await_count == 0
            elif phase in ("lost-ack", "stalled"):
                assert final.status is (
                    TaskStatus.FAILED if phase == "lost-ack" else TaskStatus.CANCELLED
                )
                assert traced.await_count == 0
                assert texts == sorted(["v2-only", "段落二。", "段落三。"])
            elif phase == "unconfirmed":
                assert final.status is TaskStatus.FAILED
                assert traced.await_count == 0
                assert sorted(["段落一。", "段落二。", "段落三。"]) == texts
            else:
                assert final.status is (
                    TaskStatus.SUCCEEDED if phase == "normal" else TaskStatus.CANCELLED
                )
                assert texts == ["v2-only"] and traced.await_count == 1
    finally:
        release.set()
        unregister(INGEST_KIND)


async def test_slow_cleanup_leaves_single_connection_for_renewal(
    postgres_dsn: str,
    database: Database,
    pool: ArqRedis,
    store: InMemoryVectorStore,
    kb_service: KnowledgeBaseService,
    loader: StubLoader,
    model: FakeEmbeddingModel,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    worker_db = Database(postgres_dsn, pool_size=1, max_overflow=0)
    worker_tasks = PostgresTaskStore(worker_db)
    tasks = PostgresTaskStore(database)
    queue = _fresh_queue()
    producer = ArqExecutor(tasks, pool=pool, queue_name=queue)
    consumer = ArqExecutor(worker_tasks, pool=pool, queue_name=queue)
    service = TaskService(tasks, producer)

    async def finish(task_id: str) -> TaskStatus:
        await Job(producer.job_id_for(task_id, 0), pool, _queue_name=queue).result(
            timeout=55, poll_delay=0.05
        )
        return (await tasks.require(task_id)).status

    await kb_service.create(KnowledgeBaseSpec(kb_id=KB))
    register_ingest_runner(
        IngestRunner(
            embedding_model=model,
            vector_store=store,
            knowledge_base=kb_service,
            loader=loader,
            config=PipelineConfig(embed_batch_size=2),
        )
    )
    try:
        async with _running(_make_worker(pool, queue, consumer, max_jobs=2)):
            seed = await service.submit(INGEST_KIND, request())
            assert await finish(seed.task_id) is TaskStatus.SUCCEEDED
            assert await store.acount(KB) == 3

            @PipelineHooks.document_chunker(STUB_TYPE)
            def one(*args):
                return [ChunkDraft(text="v2-only", ordinal=0)]

            delete = store.adelete
            submitted_id = asyncio.get_running_loop().create_future()

            async def slow_delete(*args, **kwargs):
                # 保持默认十秒心跳；用独立连接确认续租在删尾返回前已经提交。
                task_id = await submitted_id
                before = (await tasks.require(task_id)).heartbeat_at
                await asyncio.sleep(21)
                after = (await tasks.require(task_id)).heartbeat_at
                assert before is not None and after is not None and after > before
                return await delete(*args, **kwargs)

            monkeypatch.setattr(store, "adelete", slow_delete)
            renew = AsyncMock(wraps=worker_tasks._renew_lease)
            monkeypatch.setattr(worker_tasks, "_renew_lease", renew)
            task = await service.submit(INGEST_KIND, request())
            submitted_id.set_result(task.task_id)
            assert await finish(task.task_id) is TaskStatus.SUCCEEDED
            assert renew.await_count >= 2
            hits = await store.asearch(KB, [1.0, 1.0, 1.0], top_k=10)
            assert [hit.text for hit in hits] == ["v2-only"]
    finally:
        unregister(INGEST_KIND)
        await worker_db.aclose()
