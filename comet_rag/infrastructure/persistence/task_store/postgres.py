"""TaskStore 的 PostgreSQL 实现。"""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import asynccontextmanager
from datetime import datetime, timedelta
from typing import Any
from uuid import uuid4

from sqlalchemy import delete, func, literal, select, text, tuple_, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from comet_rag.core.time import Time
from comet_rag.infrastructure.persistence.sql.models import TaskEventRow, TaskRow
from comet_rag.infrastructure.persistence.sql.session import Database, affected_rows
from comet_rag.tasks.models import Task, TaskEvent, TaskStatus
from comet_rag.tasks.store import (
    TaskLeaseLost,
    TaskNotFound,
    TaskStore,
    VersionConflict,
)

#: 这些字段在 Task 上是复杂结构，落库走 JSON 列。
_JSON_FIELDS = ("request", "context", "result", "stage_history", "error")

#: 这些是标量/时间列，直接从 Task 取原值（不经 to_dict 的 ISO 编码）。
_SCALAR_FIELDS = (
    "kind",
    "owner_id",
    "idempotency_key",
    "stage",
    "result_uri",
    "resume_stage",
    "attempts",
    "max_attempts",
    "progress",
    "message",
    "worker_id",
    "created_at",
    "updated_at",
    "started_at",
    "finished_at",
    "heartbeat_at",
)


def _to_columns(task: Task) -> dict[str, Any]:
    """Task → 列值。

    JSON 字段借用 `Task.to_dict()` 的编码 —— 那套编码已被序列化往返测试
    覆盖，重写一遍只会多一份需要同步维护的真相。
    """
    encoded = task.to_dict()
    values: dict[str, Any] = {name: getattr(task, name) for name in _SCALAR_FIELDS}
    values["status"] = task.status.value
    for name in _JSON_FIELDS:
        values[name] = encoded[name]
    return values


def _to_task(row: TaskRow, claim_version: int | None) -> Task:
    """列值 → Task。走 `Task.from_dict()`，与写入端共用同一套编解码。"""
    payload: dict[str, Any] = {
        "task_id": row.task_id,
        "status": row.status,
        "version": row.version,
    }
    for name in _SCALAR_FIELDS:
        payload[name] = getattr(row, name)
    for name in _JSON_FIELDS:
        payload[name] = getattr(row, name)
    task = Task.from_dict(payload)
    task._claim_version = claim_version
    return task


# 对外事件序号从 1 开始。负序号单独记录每次原子认领的版本，不占事件流的序号。
# 主键 (task_id, seq) 可直接定位最小序号；删除任务时与其余记录一并级联清理。
_claim_version = (
    select(-func.min(TaskEventRow.seq))
    .where(TaskEventRow.task_id == TaskRow.task_id, TaskEventRow.seq < 0)
    .correlate(TaskRow)
    .scalar_subquery()
)


class PostgresTaskStore(TaskStore):
    def __init__(
        self,
        database: Database,
        *,
        on_success: Callable[[AsyncSession, Task], Awaitable[None]] | None = None,
    ) -> None:
        self._db = database
        self._on_success = on_success

    # ── 存取原语 ───────────────────────────────────────────────────────────

    async def _insert(self, task: Task) -> tuple[Task, bool]:
        try:
            async with self._db.transaction() as session:
                session.add(
                    TaskRow(task_id=task.task_id, version=0, **_to_columns(task))
                )
        except IntegrityError:
            # 唯一约束是最终裁判：两个请求即便同时预读到“不存在”，也只有
            # 一个能插入。事务回滚后读取赢家，返回与顺序重复提交相同的结果。
            if task.idempotency_key:
                existing = await self._query(
                    kind=task.kind,
                    idempotency_key=task.idempotency_key,
                    limit=1,
                )
                if existing:
                    return existing[0], False
            raise
        return task, True

    async def _load(self, task_id: str) -> Task | None:
        async with self._db.session() as session:
            row = (
                await session.execute(
                    select(TaskRow, _claim_version).where(TaskRow.task_id == task_id)
                )
            ).one_or_none()
            return _to_task(*row) if row is not None else None

    @asynccontextmanager
    async def _claim_transaction(
        self, task_id: str, *, reclaiming: bool = False
    ) -> AsyncIterator[AsyncSession]:
        """短事务内串行登记清理、换代及删除。等待清理时不能占用任务池连接。"""
        while True:
            async with self._db.transaction() as session:
                await session.scalar(
                    select(TaskRow.task_id)
                    .where(TaskRow.task_id == task_id)
                    .with_for_update()
                )
                remaining = await session.scalar(
                    select(TaskEventRow.at - func.clock_timestamp()).where(
                        TaskEventRow.task_id == task_id, TaskEventRow.seq == 0
                    )
                )
                if remaining is None or remaining <= timedelta(0):
                    yield session
                    return
            if reclaiming:
                # 回收器下一轮再看，不能因为一个任务在删尾就挡住其他过期任务。
                raise TaskLeaseLost(task_id)
            await asyncio.sleep(min(0.1, remaining.total_seconds()))

    @asynccontextmanager
    async def _hold_claim(
        self, task_id: str, timeout: float, check: Callable[[Task], None]
    ) -> AsyncIterator[None]:
        # seq=0 是私有的有界清理占用。负序号仍只记录认领，正序号仍只记录公开事件。
        # 进程失联时由数据库时钟界定占用期，迟到的退出只能清除自己的标记。
        token = uuid4().hex
        marker = delete(TaskEventRow).where(
            TaskEventRow.task_id == task_id, TaskEventRow.seq == 0
        )
        async with self._claim_transaction(task_id) as session:
            row = (
                await session.execute(
                    select(TaskRow, _claim_version).where(TaskRow.task_id == task_id)
                )
            ).one_or_none()
            if row is None:
                raise TaskNotFound(task_id)
            check(_to_task(*row))
            await session.execute(marker)
            session.add(
                TaskEventRow(
                    task_id=task_id,
                    seq=0,
                    type="cleanup",
                    message=token,
                    data={},
                    at=func.clock_timestamp() + timedelta(seconds=timeout),
                )
            )
        # 正常返回才说明外部调用已确认。错误或取消保留标记至截止时间，
        # 防止在尚不确定的调用之后立刻换代；过期标记无需后台清扫即可重用。
        yield
        async with self._db.transaction() as session:
            await session.execute(marker.where(TaskEventRow.message == token))

    async def _save_claim_change(
        self, task: Task, expected_version: int, **options: Any
    ) -> Task:
        return await self._save(task, expected_version, changing_claim=True, **options)

    async def _save(
        self,
        task: Task,
        expected_version: int,
        *,
        bump: bool = True,
        stale_before: datetime | None = None,
        preserve_heartbeat: bool = False,
        changing_claim: bool = False,
    ) -> Task:
        next_version = expected_version + 1 if bump else expected_version
        values = {**_to_columns(task), "version": next_version}
        if preserve_heartbeat:
            del values["heartbeat_at"]
        elif not bump:
            values["heartbeat_at"] = func.greatest(
                TaskRow.heartbeat_at, task.heartbeat_at
            )

        transaction = (
            self._claim_transaction(task.task_id, reclaiming=stale_before is not None)
            if changing_claim
            else self._db.transaction()
        )
        async with transaction as session:
            # 比较与写入必须在同一条语句里。分成"先查后写"会留出窗口，
            # 两个请求可能都读到同一个版本号、都认为自己该赢。
            if (
                bump
                and task.status is TaskStatus.SUCCEEDED
                and self._on_success is not None
            ):
                current = (
                    await session.execute(
                        select(TaskRow.status, TaskRow.result)
                        .where(
                            TaskRow.task_id == task.task_id,
                            TaskRow.version == expected_version,
                        )
                        .with_for_update()
                    )
                ).one_or_none()
                if current and current[0] in (
                    TaskStatus.RUNNING.value,
                    TaskStatus.CANCELLING.value,
                ):
                    await self._on_success(session, task)
                    values["context"] = task.context
                elif (
                    current
                    and current[0] == TaskStatus.SUCCEEDED.value
                    and task.result != current[1]
                ):
                    raise TaskLeaseLost(task.task_id)
            stmt = (
                update(TaskRow)
                .where(
                    TaskRow.task_id == task.task_id,
                    TaskRow.version == expected_version,
                )
                .values(**values)
            )
            claiming = bump and task._claim_version == next_version
            if not claiming:
                stmt = stmt.where(
                    _claim_version.is_not_distinct_from(task._claim_version)
                )
            if stale_before is not None:
                stmt = stmt.where(
                    func.coalesce(
                        TaskRow.heartbeat_at, TaskRow.started_at, TaskRow.updated_at
                    )
                    < stale_before
                )
            # RETURNING 是本次条件写入的结果；提交后再读可能已经是下一次认领。
            written = (
                await session.execute(stmt.returning(TaskRow))
            ).scalar_one_or_none()
            if written is None:
                # 没更新到：要么任务不存在，要么版本被别人改过。区分开来，
                # 因为调用方对两者的处理完全不同（放弃 vs 重读后重试）。
                current = await session.get(TaskRow, task.task_id)
                if current is None:
                    raise TaskNotFound(task.task_id)
                if current.version == expected_version:
                    raise TaskLeaseLost(task.task_id)
                raise VersionConflict(
                    f"任务 {task.task_id} 版本 {current.version} ≠ 期望 {expected_version}"
                )

            if claiming:
                # 与 RUNNING 状态共用本事务；回执返回前数据库就能区分前后两次认领。
                session.add(
                    TaskEventRow(
                        task_id=task.task_id,
                        seq=-next_version,
                        at=task.updated_at,
                        type="claim",
                        message="",
                        data={},
                    )
                )
            task.version = next_version
            return _to_task(written, task._claim_version)

    async def _remove(self, task_id: str) -> bool:
        async with self._claim_transaction(task_id) as session:
            result = await session.execute(
                delete(TaskRow).where(TaskRow.task_id == task_id)
            )
            return bool(affected_rows(result))

    async def _query(
        self,
        *,
        kind: str | None = None,
        status: TaskStatus | None = None,
        owner_id: str | None = None,
        idempotency_key: str | None = None,
        limit: int = 50,
        offset: int = 0,
        before: tuple[datetime, str] | None = None,
    ) -> list[Task]:
        stmt = select(TaskRow).order_by(
            TaskRow.created_at.desc(), TaskRow.task_id.desc()
        )
        if before is not None:
            stmt = stmt.where(
                tuple_(TaskRow.created_at, TaskRow.task_id)
                < tuple_(literal(before[0]), literal(before[1]))
            )
        if kind is not None:
            stmt = stmt.where(TaskRow.kind == kind)
        if status is not None:
            stmt = stmt.where(TaskRow.status == status.value)
        if owner_id is not None:
            stmt = stmt.where(TaskRow.owner_id == owner_id)
        if idempotency_key is not None:
            stmt = stmt.where(TaskRow.idempotency_key == idempotency_key)

        async with self._db.session() as session:
            rows = await session.execute(
                stmt.add_columns(_claim_version).limit(limit).offset(offset)
            )
            return [_to_task(row, generation) for row, generation in rows]

    async def _append_event(
        self,
        task_id: str,
        type: str,
        message: str = "",
        data: dict[str, Any] | None = None,
    ) -> TaskEvent:
        """追加事件。序号在**父任务行的排他锁**下分配。

        最初写成"子查询取 max(seq)+1，主键冲突就重试"，12 路并发下直接崩了 ——
        冲突会级联，重试次数再加也只是把失败概率往后推。根因是那个方案里
        并发写入者全都在抢同一个号，冲突是**必然**而非偶然。

        改成先 `SELECT ... FOR NO KEY UPDATE` 锁住父任务行：同一任务的事件写入被
        串行化，序号分配不再有竞争；不同任务之间照样并行，因为锁的粒度是行。
        实际负载下这几乎没有代价 —— 一个任务同时只会有一个 runner 在推进它。
        """
        now = Time.now()
        async with self._db.transaction() as session:
            locked = (
                await session.execute(
                    select(TaskRow.task_id)
                    .where(TaskRow.task_id == task_id)
                    .with_for_update(key_share=True)  # FOR NO KEY UPDATE，互斥分配 seq
                )
            ).scalar_one_or_none()
            if locked is None:
                raise TaskNotFound(task_id)

            next_seq = (
                await session.execute(
                    select(func.coalesce(func.max(TaskEventRow.seq), 0) + 1).where(
                        TaskEventRow.task_id == task_id, TaskEventRow.seq > 0
                    )
                )
            ).scalar_one()
            session.add(
                TaskEventRow(
                    task_id=task_id,
                    seq=next_seq,
                    at=now,
                    type=type,
                    message=message,
                    data=data or {},
                )
            )

        return TaskEvent(
            task_id=task_id,
            seq=next_seq,
            at=now,
            type=type,
            message=message,
            data=data or {},
        )

    async def events(self, task_id: str, *, after_seq: int = 0) -> list[TaskEvent]:
        async with self._db.session() as session:
            rows = (
                await session.execute(
                    select(TaskEventRow)
                    .where(
                        TaskEventRow.task_id == task_id,
                        TaskEventRow.seq > max(after_seq, 0),
                    )
                    .order_by(TaskEventRow.seq)
                )
            ).scalars()
            return [
                TaskEvent(
                    task_id=row.task_id,
                    seq=row.seq,
                    at=row.at,
                    type=row.type,
                    message=row.message,
                    data=row.data or {},
                )
                for row in rows
            ]

    # ── 运维 ───────────────────────────────────────────────────────────────

    async def ping(self) -> bool:
        async with self._db.session() as session:
            return (await session.execute(text("SELECT 1"))).scalar_one() == 1


__all__ = ["PostgresTaskStore"]
