"""迁移在临时 schema 上运行，两条连接分别充当写入者和降级操作者。"""

from __future__ import annotations

import asyncio
from collections.abc import Callable
from uuid import uuid4

import pytest
from alembic.config import Config
from alembic.migration import MigrationContext
from alembic.operations import Operations
from alembic.script import ScriptDirectory
from sqlalchemy import Connection, text
from sqlalchemy.ext.asyncio import AsyncConnection

from comet_rag.infrastructure.persistence.sql import Database

pytestmark = pytest.mark.integration


async def test_revision_downgrade_serializes_writer_before_check(
    database: Database,
) -> None:
    schema = f"test_revision_{uuid4().hex}"
    revision = ScriptDirectory.from_config(Config("alembic.ini")).get_revision(
        "6c31f4e2a9d7"
    )
    assert revision is not None

    def migrate(conn: Connection, operation: Callable[[], None]) -> None:
        with Operations.context(MigrationContext.configure(conn)):
            operation()

    async def downgrade(conn: AsyncConnection) -> None:
        async with conn.begin():
            await conn.execute(text(f"SET LOCAL search_path TO {schema}"))
            await conn.execute(text("SET LOCAL lock_timeout = '8s'"))
            await conn.run_sync(migrate, revision.module.downgrade)

    async with database.engine.connect() as writer, database.engine.connect() as ddl:
        async with writer.begin():
            await writer.execute(text(f"CREATE SCHEMA {schema}"))
        try:
            async with writer.begin():
                await writer.execute(text(f"SET LOCAL search_path TO {schema}"))
                await writer.execute(
                    text(
                        "CREATE TABLE knowledge_bases (kb_id varchar(128) PRIMARY KEY)"
                    )
                )
                await writer.run_sync(migrate, revision.module.upgrade)
                await writer.execute(text("INSERT INTO knowledge_bases VALUES ('kb')"))
            async with ddl.begin():
                ddl_pid = await ddl.scalar(text("SELECT pg_backend_pid()"))
            async with asyncio.TaskGroup() as group, writer.begin():
                await writer.execute(text(f"SET LOCAL search_path TO {schema}"))
                await writer.execute(
                    text(
                        "INSERT INTO documents (kb_id, source_id, source, file_type, metadata, created_at, updated_at) "
                        "VALUES ('kb', 'protected', 'doc', 'md', '{}', now(), now())"
                    )
                )

                # 判空若先于加锁，读者此时看不到未提交的记录，随后会删掉它。
                async def attempt() -> None:
                    with pytest.raises(RuntimeError, match="非空表 documents"):
                        await downgrade(ddl)

                group.create_task(attempt())
                async with asyncio.timeout(5):
                    while not await writer.scalar(
                        text("SELECT pg_backend_pid() = ANY(pg_blocking_pids(:ddl))"),
                        {"ddl": ddl_pid},
                    ):
                        await asyncio.sleep(0.01)
            async with writer.begin():
                await writer.execute(text(f"SET LOCAL search_path TO {schema}"))
                assert (
                    await writer.scalar(text("SELECT source_id FROM documents"))
                    == "protected"
                )
                await writer.execute(text("DELETE FROM documents"))
            await downgrade(ddl)
            async with writer.begin():
                for table in ("documents", "document_revisions", "document_parents"):
                    assert (
                        await writer.scalar(
                            text("SELECT to_regclass(:name)"),
                            {"name": f"{schema}.{table}"},
                        )
                        is None
                    )
        finally:
            async with writer.begin():
                await writer.execute(text(f"DROP SCHEMA {schema} CASCADE"))
