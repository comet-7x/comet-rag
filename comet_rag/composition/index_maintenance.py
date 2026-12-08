"""按 KB/source/revision 精确回滚或回收已发布索引。"""

from __future__ import annotations

import argparse
import asyncio

from comet_rag.composition.bootstrap import build_database, build_vector_store
from comet_rag.config.schemas import Backend
from comet_rag.config.settings import get_config
from comet_rag.infrastructure.persistence.document_store.postgres import (
    PostgresDocumentStore,
)
from comet_rag.ports import BaseVectorStore
from comet_rag.ports.document_store import RevisionKey
from comet_rag.ports.published_index import physical_chunk_id


async def purge_index(
    store: PostgresDocumentStore, vectors: BaseVectorStore, key: RevisionKey
) -> None:
    """先封存，后删除。丢回执可使用同一 manifest 从头重放。"""
    manifest = await store.aindex_manifest(key)
    await store.apurge_inactive_revision(key)
    for start in range(0, manifest.child_count, 256):
        ids = [
            physical_chunk_id(key, ordinal)
            for ordinal in range(start, min(start + 256, manifest.child_count))
        ]
        await vectors.adelete(key.kb_id, ids=ids)


async def _run(action: str, key: RevisionKey) -> None:
    config = get_config()
    if (
        config.backends.index_versions == "off"
        or config.backends.task_store is not Backend.POSTGRES
        or config.backends.vector_store is not Backend.MILVUS
    ):
        raise ValueError("维护需要启用版本读取、PostgreSQL 和 Milvus")
    database = build_database(config)
    try:
        documents = PostgresDocumentStore(database)
        if action == "rollback":
            await documents.arollback_index(key)
            return
        vectors = build_vector_store(config)
        try:
            await purge_index(documents, vectors, key)
        finally:
            await vectors.aclose()
    finally:
        await database.aclose()


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("action", choices=("rollback", "purge"))
    parser.add_argument("kb")
    parser.add_argument("source")
    parser.add_argument("revision")
    args = parser.parse_args()
    asyncio.run(_run(args.action, RevisionKey(args.kb, args.source, args.revision)))


if __name__ == "__main__":
    main()
