from __future__ import annotations

from uuid import uuid4

import pytest

from comet_rag.composition.index_maintenance import purge_index
from comet_rag.engines.pipelines import PipelineConfig, PipelineHooks
from comet_rag.infrastructure.persistence.document_store.postgres import (
    PostgresDocumentStore,
)
from comet_rag.infrastructure.persistence.knowledge_base.postgres import (
    PostgresKnowledgeBaseRepository,
)
from comet_rag.infrastructure.persistence.task_store.postgres import PostgresTaskStore
from comet_rag.infrastructure.task_execution.arq import ArqExecutor
from comet_rag.ports import VectorRecord
from comet_rag.ports.document_store import (
    ActiveRevisionDeletion,
    RevisionConflict,
    RevisionDraft,
    RevisionKey,
    RevisionNotReady,
    RevisionStatus,
)
from comet_rag.ports.published_index import logical_chunk_id, physical_chunk_id
from comet_rag.services.ingestion import (
    INGEST_KIND,
    IngestRunner,
    register_ingest_runner,
)
from comet_rag.services.knowledge_base import KnowledgeBaseService, KnowledgeBaseSpec
from comet_rag.services.retrieval import RetrievalService, SearchMode, SearchQuery
from comet_rag.tasks import TaskService, TaskStatus
from comet_rag.tasks.runner import TaskCancelled, unregister
from comet_rag.tasks.store import TaskLeaseLost
from tests.contracts.support import wait_for_terminal
from tests.integration.arq_support import _fresh_queue, _make_worker, _running
from tests.integration.arq_support import pool as pool
from tests.unit.services.test_ingestion import (
    DIM,
    MODEL,
    STUB_TYPE,
    request,
)
from tests.unit.services.test_ingestion import (
    calls as calls,
)
from tests.unit.services.test_ingestion import (
    loader as loader,
)
from tests.unit.services.test_ingestion import (
    model as model,
)
from tests.unit.services.test_ingestion import (
    source_file as source_file,
)
from tests.unit.services.test_ingestion import (
    stub_hooks as stub_hooks,
)

pytestmark = pytest.mark.integration


async def test_accepted_legacy_tail_delete_replayed_after_published_retry(
    database, pool, milvus_uri, milvus_database, model, loader, monkeypatch
):
    from pymilvus import AsyncMilvusClient

    from comet_rag.infrastructure.persistence.vector_store.milvus import (
        MilvusStore,
        collection_name_for,
    )

    prefix = "vr" + uuid4().hex[:8]
    kb = "kb" + uuid4().hex[:8]
    vectors = MilvusStore(
        endpoint=milvus_uri,
        database_name=milvus_database,
        prefix=prefix,
        consistency_level="Strong",
    )
    observer = AsyncMilvusClient(uri=milvus_uri, db_name=milvus_database)
    name = collection_name_for(kb, prefix=prefix)
    knowledge = KnowledgeBaseService(
        repository=PostgresKnowledgeBaseRepository(database),
        vector_store=vectors,
        embedding_model=MODEL,
        embedding_dim=DIM,
    )
    await knowledge.create(KnowledgeBaseSpec(kb_id=kb))
    tasks = PostgresTaskStore(database)
    queue = _fresh_queue()
    producer = ArqExecutor(tasks, pool=pool, queue_name=queue)
    worker = ArqExecutor(tasks, pool=pool, queue_name=queue)
    svc = TaskService(tasks, producer)

    def runner(**options):
        register_ingest_runner(
            IngestRunner(
                embedding_model=model,
                vector_store=vectors,
                knowledge_base=knowledge,
                loader=loader,
                config=PipelineConfig(embed_batch_size=2),
                **options,
            )
        )

    runner()
    chunks = ["old one", "old two", "old three"]

    @PipelineHooks.chunker(STUB_TYPE)
    def chunk(*args):
        return chunks.copy()

    payload = []
    actual = vectors._async.delete

    async def lose_ack(collection_name, *, ids):
        receipt = await actual(collection_name, ids=ids)
        payload.extend(ids)
        print(
            "Milvus first delete acknowledged",
            collection_name,
            ids,
            receipt,
            flush=True,
        )
        raise ConnectionError("discard confirmed receipt at caller")

    try:
        async with _running(_make_worker(pool, queue, worker, max_jobs=2)):

            async def submit():
                task = await svc.submit(INGEST_KIND, request(kb_id=kb), max_attempts=1)
                return await wait_for_terminal(tasks, task.task_id, timeout=45)

            assert (await submit()).status is TaskStatus.SUCCEEDED
            chunks[:] = ["short"]
            monkeypatch.setattr(vectors._async, "delete", lose_ack)
            failed = await submit()
            assert failed.status is TaskStatus.FAILED and len(payload) == 2, (
                failed.error
            )
            monkeypatch.setattr(vectors._async, "delete", actual)
            chunks[:] = ["next-0", "next-1", "next-2"]
            published = PostgresDocumentStore(database)
            tasks._on_success = published.publish_task_result
            runner(published_index=published)
            retrieval = RetrievalService(
                embedding_model=model, vector_store=vectors, published_index=published
            )
            await svc.retry(failed.task_id, from_scratch=True, reset_attempts=False)
            success = await wait_for_terminal(tasks, failed.task_id, timeout=45)
            assert success.status is TaskStatus.SUCCEEDED, success.error

            async def read():
                result = await retrieval.search(
                    SearchQuery(query="next", kb_id=kb, top_k=3)
                )
                return sorted((hit.id, hit.text) for hit in result.chunks)

            before = await read()
            assert sorted(t for _, t in before) == chunks
            receipt = await observer.delete(name, ids=list(payload))
            print("Milvus replay acknowledged", receipt, flush=True)
            after = await read()
            raw = await observer.query(
                name,
                filter='text like "next%"',
                output_fields=["id", "text", "metadata"],
                consistency_level="Strong",
            )
            print(
                "actual observed",
                before,
                after,
                [(r["id"], r["text"]) for r in raw],
                flush=True,
            )
            assert after == before and sorted(r["text"] for r in raw) == chunks
            assert len(raw) == 3 and all(r["id"].startswith("v1:") for r in raw)
            assert {(r["id"].rsplit(":", 1)[-1], r["text"]) for r in raw} == set(before)
            assert (await tasks.require(failed.task_id)).status is TaskStatus.SUCCEEDED
    finally:
        unregister(INGEST_KIND)
        await knowledge.delete(kb)
        await vectors.aclose()
        await observer.close()


@pytest.fixture
async def version_stores(database, milvus_uri, milvus_database):
    from comet_rag.infrastructure.persistence.vector_store.milvus import MilvusStore

    docs = PostgresDocumentStore(database)
    tasks = PostgresTaskStore(database, on_success=docs.publish_task_result)
    vectors = MilvusStore(
        endpoint=milvus_uri,
        database_name=milvus_database,
        prefix="version_" + uuid4().hex[:8],
    )
    knowledge = KnowledgeBaseService(
        repository=PostgresKnowledgeBaseRepository(database),
        vector_store=vectors,
        embedding_model=MODEL,
        embedding_dim=DIM,
        published_index=docs,
    )
    kb = "kb" + uuid4().hex[:8]
    await knowledge.create(KnowledgeBaseSpec(kb_id=kb))
    try:
        yield docs, tasks, vectors, knowledge, kb
    finally:
        await knowledge.delete(kb)
        await vectors.aclose()


async def reserve(docs, tasks, kb, source, texts):
    task = await tasks.create(INGEST_KIND)
    claim = await tasks.transition(task.task_id, TaskStatus.RUNNING, worker_id="same")
    key = RevisionKey(kb, source, uuid4().hex)
    draft = RevisionDraft(
        key,
        "a" * 64,
        0,
        len(texts),
        source,
        "txt",
        {"index_layout": "v1", "index_claim": claim.version},
        task_id=task.task_id,
    )
    await docs.areserve_for_claim(draft, claim.version)
    return claim, key


async def write_revision(vectors, key, texts):
    records = [
        VectorRecord(
            physical_chunk_id(key, i),
            text,
            [1, 0, 0],
            {
                "source_id": key.source_id,
                "document_revision": key.revision_id,
                "chunk_index": i,
            },
        )
        for i, text in enumerate(texts)
    ]
    return await vectors.aupsert(key.kb_id, records)


async def finish(tasks, claim, key):
    return await tasks.transition(
        claim.task_id,
        TaskStatus.SUCCEEDED,
        result={
            "kb_id": key.kb_id,
            "source_id": key.source_id,
            "index_revision": key.revision_id,
        },
    )


async def test_publication_contention_and_rollback(version_stores):
    docs, tasks, vectors, knowledge, kb = version_stores
    source = "same"
    first, k1 = await reserve(docs, tasks, kb, source, ["one"])
    await write_revision(vectors, k1, ["one"])
    await docs.amark_ready(k1)
    await finish(tasks, first, k1)
    stale, k2 = await reserve(docs, tasks, kb, source, ["stale"])
    await write_revision(vectors, k2, ["stale"])
    await docs.amark_ready(k2)
    winner, k3 = await reserve(docs, tasks, kb, source, ["three"])
    # 两个在途版本；即使较早的 worker 先返回，也不能越过后续版本的预留。
    with pytest.raises(RevisionConflict):
        await finish(tasks, stale, k2)
    assert (await tasks.require(stale.task_id)).status is TaskStatus.RUNNING
    with pytest.raises(RevisionNotReady):
        await finish(tasks, winner, k3)
    assert await docs.aactive_sources(kb) == {source: k1.revision_id}
    await write_revision(vectors, k3, ["three"])
    await docs.amark_ready(k3)

    # 模拟事务内完成指针切换后，本地持久化失败。任务回执和指针一起回滚。
    async def fail_transaction(session, task):
        await docs.publish_task_result(session, task)
        raise RuntimeError("rollback before committing")

    faulty = PostgresTaskStore(tasks._db, on_success=fail_transaction)
    with pytest.raises(RuntimeError, match="rollback before committing"):
        await finish(faulty, winner, k3)
    assert await docs.aactive_sources(kb) == {source: k1.revision_id}
    assert (await tasks.require(winner.task_id)).status is TaskStatus.RUNNING
    await finish(tasks, winner, k3)
    assert await docs.aactive_sources(kb) == {source: k3.revision_id}
    assert await docs.arollback_index(k3) == k1
    assert await docs.aactive_sources(kb) == {source: k1.revision_id}
    with pytest.raises(ActiveRevisionDeletion):
        await purge_index(docs, vectors, k1)
    await purge_index(docs, vectors, k3)
    await purge_index(docs, vectors, k3)
    assert (await docs.aindex_manifest(k3)).status is RevisionStatus.PURGED
    raw = await vectors.asearch(kb, [1, 0, 0], top_k=5)
    assert {row.text for row in raw} == {"one", "stale"}
    with pytest.raises(RevisionConflict):
        await docs.arollback_index(k3)


async def test_cancellation_and_reused_worker_cannot_publish(version_stores):
    docs, tasks, vectors, _, kb = version_stores
    old, key = await reserve(docs, tasks, kb, "source", ["old"])
    await write_revision(vectors, key, ["old"])
    await docs.amark_ready(key)
    await tasks.transition(old.task_id, TaskStatus.CANCELLING)
    with pytest.raises(TaskCancelled):
        await finish(tasks, old, key)
    assert (await tasks.require(old.task_id)).status is TaskStatus.CANCELLING
    await tasks.transition(old.task_id, TaskStatus.FAILED)
    await tasks.transition(old.task_id, TaskStatus.PENDING, attempts=0)
    await tasks.transition(old.task_id, TaskStatus.RUNNING, worker_id="same")
    with pytest.raises(TaskLeaseLost):
        await finish(tasks, old, key)
    with pytest.raises(RevisionConflict):
        await docs.aactivate_revision(key)
    assert await docs.aactive_sources(kb) == {}


async def test_pre_rank_visibility_in_all_channels(version_stores, model):
    docs, tasks, vectors, knowledge, kb = version_stores
    source = "changing"
    # 历史记录既包含服务生成的 source_id，也可来自早期直接写入，缺少此字段。
    await vectors.aupsert(
        kb,
        [
            VectorRecord(
                "legacy",
                "needle legacy",
                [0, 1, 0],
                {"source_id": source, "tag": "visible"},
            ),
            VectorRecord("missing", "needle external", [0, 1, 0], {"tag": "other"}),
        ],
    )
    retrieval = RetrievalService(
        embedding_model=model,
        vector_store=vectors,
        keyword_search=vectors,
        published_index=docs,
    )

    async def search(mode, tag):
        result = await retrieval.search(
            SearchQuery(
                query="needle",
                kb_id=kb,
                top_k=1,
                fetch_k=1,
                filter={"tag": tag},
                mode=mode,
            )
        )
        return [(r.id, r.text) for r in result.chunks]

    old, key = await reserve(docs, tasks, kb, source, ["needle active"])
    staged = [
        VectorRecord(
            physical_chunk_id(key, 0),
            "needle active",
            [1, 0, 0],
            {
                "source_id": source,
                "document_revision": key.revision_id,
                "tag": "visible",
            },
        )
    ]
    await vectors.aupsert(kb, staged)
    for mode in SearchMode:
        assert await search(mode, "visible") == [("legacy", "needle legacy")]
    await docs.amark_ready(key)
    await finish(tasks, old, key)
    # 大量得分更高的未发布候选不能占用 fetch_k=1 的唯一位置。
    _, hidden = await reserve(docs, tasks, kb, source, ["needle"] * 12)
    await vectors.aupsert(
        kb,
        [
            VectorRecord(
                physical_chunk_id(hidden, i),
                "needle",
                model._vector("needle"),
                {
                    "source_id": source,
                    "document_revision": hidden.revision_id,
                    "tag": "visible",
                },
            )
            for i in range(12)
        ],
    )
    for mode in SearchMode:
        assert await search(mode, "visible") == [
            (logical_chunk_id(source, 0), "needle active")
        ]
        assert await search(mode, "other") == [("missing", "needle external")]
    assert (await knowledge.get(kb)).chunk_count == 2
    assert await docs.aactive_sources("other-" + kb) == {}


async def test_retired_key_replay_and_scope(version_stores, model):
    docs, tasks, vectors, knowledge, kb = version_stores
    other = kb + "o"
    source = "shared"
    await knowledge.create(KnowledgeBaseSpec(kb_id=other))
    retrieval = RetrievalService(
        embedding_model=model, vector_store=vectors, published_index=docs
    )

    async def publish(target, texts):
        task, key = await reserve(docs, tasks, target, source, texts)
        await write_revision(vectors, key, texts)
        await docs.amark_ready(key)
        await finish(tasks, task, key)
        return key

    try:
        old = await publish(kb, ["old"])
        await publish(other, ["other"])
        await publish(kb, ["new-0", "new-1", "new-2"])
        # 真实旧版本清理已提交；随后同样的物理键可以安全重放。
        await purge_index(docs, vectors, old)
        await vectors._async.delete(vectors._name(kb), ids=[physical_chunk_id(old, 0)])
        for target, want in ((kb, ["new-0", "new-1", "new-2"]), (other, ["other"])):
            hits = await retrieval.search(
                SearchQuery(query="any", kb_id=target, top_k=5)
            )
            assert sorted(h.text for h in hits.chunks) == want
            assert len({h.id for h in hits.chunks}) == len(want)
    finally:
        await knowledge.delete(other)
