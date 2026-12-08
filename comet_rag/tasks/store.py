"""以 CAS 和状态机守卫维护任务状态的存储抽象。"""

from __future__ import annotations

import asyncio
from abc import ABC, abstractmethod
from collections.abc import AsyncIterator, Callable
from contextlib import asynccontextmanager
from datetime import datetime, timedelta
from functools import cached_property
from typing import Any
from weakref import WeakValueDictionary

from comet_rag.core.logging import logger
from comet_rag.core.time import Time

from .models import (
    FIELD_NAMES,
    StageRecord,
    Task,
    TaskError,
    TaskEvent,
    TaskStatus,
    new_task_id,
)
from .states import InvalidTransition, TaskCancelled, assert_transition


class TaskNotFound(LookupError):
    pass


class VersionConflict(RuntimeError):
    """乐观锁冲突：期间有别人写过这条记录。调用方应重读后重试。"""


class TaskBusy(RuntimeError):
    """对在跑的任务做了只能对静止任务做的操作（如 delete）。"""


class TaskLeaseLost(RuntimeError):
    """当前执行尝试已失去所有权，不得继续续租或执行。"""


# 这些字段不许经 update() 改：status 必须走 transition()，其余是不可变身份
_IMMUTABLE = frozenset({"task_id", "kind", "created_at", "version", "status"})

#: 内部 read-modify-write 撞版本时的重读次数。冲突本就罕见（同一任务同时
#: 只有一个 runner 在推进），几次足够；再多只是把真正的死锁拖成慢性病。
_CAS_RETRIES = 5


class TaskStore(ABC):
    """任务态存储。抽象类，子类需要实现以下7个方法。"""

    # 抽象方法
    @abstractmethod
    async def _insert(self, task: Task) -> tuple[Task, bool]:
        """原子插入，返回 ``(落库任务, 是否新建)``。

        带幂等键的并发插入必须让一个写入者获胜，其余返回赢家；不能把唯一
        约束冲突泄漏成 500。
        """

    @abstractmethod
    async def _load(self, task_id: str) -> Task | None:
        """返回**副本**。返回活对象会让调用方绕过 CAS 直接改库。"""

    @abstractmethod
    async def _save(
        self,
        task: Task,
        expected_version: int,
        *,
        bump: bool = True,
        stale_before: datetime | None = None,
        preserve_heartbeat: bool = False,
    ) -> Task:
        """CAS 写入：版本不符抛 VersionConflict；成功则 version += 1。

        preserve_heartbeat 要求保留写入瞬间的心跳；普通业务更新没有续租权限。
        回收传入 stale_before 时，存储须在同一写操作复验租约仍然过期。
        `bump=False` 用于**纯运维写入**（目前只有心跳）：它每隔几秒就要写一次，
        若也涨版本号，会把所有 runner 手里的 expected_version 撞失效，
        乐观锁退化成「不停重试」。语义上心跳不属于任务状态的变更。
        """

    @abstractmethod
    async def _remove(self, task_id: str) -> bool: ...

    @abstractmethod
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
    ) -> list[Task]: ...

    @abstractmethod
    async def _append_event(
        self,
        task_id: str,
        type: str,
        message: str = "",
        data: dict[str, Any] | None = None,
    ) -> TaskEvent: ...

    @abstractmethod
    async def events(self, task_id: str, *, after_seq: int = 0) -> list[TaskEvent]: ...

    @cached_property
    def _claim_locks(self) -> WeakValueDictionary[str, asyncio.Lock]:
        return WeakValueDictionary()

    def _claim_lock(self, task_id: str) -> asyncio.Lock:
        return self._claim_locks.setdefault(task_id, asyncio.Lock())

    @asynccontextmanager
    async def _hold_claim(
        self, task_id: str, timeout: float, check: Callable[[Task], None]
    ) -> AsyncIterator[None]:
        """同一任务的撤销或换代与外部收尾互斥；取消受理与续租仍可进行。"""
        async with self._claim_lock(task_id):
            check(await self.require(task_id))
            yield

    async def _save_claim_change(
        self, task: Task, expected_version: int, **options: Any
    ) -> Task:
        # 进程内默认实现。共享存储应在自身事务内与 _hold_claim 配对。
        async with self._claim_lock(task.task_id):
            return await self._save(task, expected_version, **options)

    # 模板方法（所有实现共用）
    async def create(
        self,
        kind: str,
        *,
        request: Any = None,
        owner_id: str | None = None,
        idempotency_key: str | None = None,
        max_attempts: int = 1,
        **fields: Any,
    ) -> Task:
        """创建任务。带 idempotency_key 时重复提交返回既有任务，不新建。"""
        task = Task(
            task_id=new_task_id(),
            kind=kind,
            request=request,
            owner_id=owner_id,
            idempotency_key=idempotency_key,
            max_attempts=max_attempts,
            **fields,
        )
        persisted, created = await self._insert(task)
        if created:
            await self._append_event(
                persisted.task_id, "created", f"任务已创建（{kind}）"
            )
        return persisted

    async def get(self, task_id: str) -> Task | None:
        return await self._load(task_id)

    async def require(self, task_id: str) -> Task:
        task = await self._load(task_id)
        if task is None:
            raise TaskNotFound(task_id)
        return task

    async def list_tasks(
        self,
        *,
        kind: str | None = None,
        status: TaskStatus | None = None,
        owner_id: str | None = None,
        limit: int = 50,
        offset: int = 0,
    ) -> list[Task]:
        """带过滤与分页。"""
        return await self._query(
            kind=kind, status=status, owner_id=owner_id, limit=limit, offset=offset
        )

    async def list_pending_before(
        self, before: tuple[datetime, str] | None, *, limit: int
    ) -> list[Task]:
        """按 (created_at, task_id) 倒序返回严格早于游标的一页待投递任务。"""
        return await self._query(status=TaskStatus.PENDING, before=before, limit=limit)

    async def _cas(
        self,
        task_id: str,
        expected_version: int | None,
        mutate: Callable[[Task], Any],
        *,
        bump: bool = True,
        stale_before: datetime | None = None,
    ) -> tuple[Task, Any]:
        """执行 CAS 更新。

        内部冲突会重读重试；调用方显式传入版本时，冲突必须原样抛出。
        `mutate` 因此必须是可重复执行的纯内存操作。
        """
        conflict: VersionConflict | None = None
        for _ in range(_CAS_RETRIES):
            task = await self.require(task_id)
            self._check_version(task, expected_version)
            was_active = task.status.is_active
            old_beat = task.heartbeat_at
            owner = (task.worker_id, task.attempts, task._claim_version, was_active)
            extra = mutate(task)
            next_owner = (
                task.worker_id,
                task.attempts,
                task._claim_version,
                task.status.is_active,
            )
            save = self._save_claim_change if owner != next_owner else self._save
            try:
                saved = await save(
                    task,
                    expected_version=task.version,
                    bump=bump,
                    stale_before=stale_before,
                    preserve_heartbeat=bump
                    and was_active
                    and task.status.is_active
                    and task.heartbeat_at == old_beat,
                )
            except VersionConflict as exc:
                if expected_version is not None:
                    raise  # 调用方的版本假设，不能替它重试
                conflict = exc
                continue
            return saved, extra
        raise conflict  # type: ignore[misc]  —— 循环至少跑一轮，必然已赋值

    async def update(
        self, task_id: str, *, expected_version: int | None = None, **fields: Any
    ) -> Task:
        """改非状态字段。传 expected_version 即启用乐观锁。"""
        self._check_fields(fields)
        return await self._update_guarded(
            task_id, expected_version=expected_version, **fields
        )

    async def _update_guarded(
        self,
        task_id: str,
        *,
        guard: Callable[[Task], None] | None = None,
        expected_version: int | None = None,
        **fields: Any,
    ) -> Task:
        self._check_fields(fields)

        def mutate(task: Task) -> None:
            if guard is not None:
                guard(task)
            for k, v in fields.items():
                setattr(task, k, v)
            task.updated_at = Time.now()

        saved, _ = await self._cas(task_id, expected_version, mutate)
        return saved

    async def _put_context(
        self, task_id: str, values: dict[str, Any], *, guard: Callable[[Task], None]
    ) -> Task:
        """合并在 CAS 内完成，重读不能丢掉其他并发写入的 context 键。"""

        def mutate(task: Task) -> None:
            guard(task)
            task.context = {**task.context, **values}
            task.updated_at = Time.now()

        saved, _ = await self._cas(task_id, None, mutate)
        return saved

    async def transition(
        self,
        task_id: str,
        to: TaskStatus,
        *,
        expected_version: int | None = None,
        note: str | None = None,
        **fields: Any,
    ) -> Task:
        """**唯一**能改 status 的入口：先过状态机守卫，再统一维护时间戳与事件。

        守卫在 `_cas` 的每一轮里重新过一遍 —— 重读之后状态可能已经变了，
        拿旧状态判定过的迁移未必还合法。

        续跑锚点也在这一层**补写**（模板方法规则，不是调用方的事）：迁往
        PENDING 或 FAILED 时，调用方没显式传 `resume_stage` 且库里为空，就补
        本轮回读快照的 `task.stage`。必须在 CAS 内算 —— 调用方手里可能只有
        候选查询的旧快照（见 `_reclaim`），在 CAS 外算会把锚点写到上一个阶段。
        只补不覆盖：移交窗口里已有的锚点比 stage 更准（stage 只由 enter_stage
        改写，跨 transition 留旧值），覆盖它会把锚点拨回一格。
        """
        self._check_fields(fields)
        return await self._transition_guarded(
            task_id, to, expected_version=expected_version, note=note, **fields
        )

    async def _transition_guarded(
        self,
        task_id: str,
        to: TaskStatus,
        *,
        guard: Callable[[Task], None] | None = None,
        expected_version: int | None = None,
        note: str | None = None,
        stale_before: datetime | None = None,
        on_committed: Callable[[Task], None] | None = None,
        **fields: Any,
    ) -> Task:
        """transition 的内核：所有权与状态机守卫在每一轮 CAS 中一起复验。"""
        self._check_fields(fields)

        def mutate(task: Task) -> TaskStatus:
            if guard is not None:
                guard(task)
            frm = task.status
            assert_transition(frm, to)

            for k, v in fields.items():
                setattr(task, k, v)
            task.status = to
            now = Time.now()
            task.updated_at = now
            if frm is TaskStatus.PENDING and to is TaskStatus.RUNNING:
                task._claim_version = task.version + 1
            if to is TaskStatus.RUNNING:
                task.started_at = task.started_at or now
                task.finished_at = None
                task.heartbeat_at = now
            elif to is TaskStatus.PENDING:
                task.finished_at = None
                task.heartbeat_at = None
                task.worker_id = None
                # 带着错误退回排队 = 可重试失败或租约回收。此时当前阶段的留痕
                # 还开着口，必须在这里收成 failed；否则续跑时 enter_stage 会
                # 把这条失败记录关成 "succeeded"，阶段历史就骗人了。
                if task.error is not None:
                    self._close_stage(task, "failed")
                self._anchor_if_missing(task, fields)
            elif to.is_terminal:
                task.finished_at = now
                task.heartbeat_at = None
                self._close_stage(
                    task, "succeeded" if to is TaskStatus.SUCCEEDED else to.value
                )
                if to is TaskStatus.SUCCEEDED:
                    task.progress = 1.0
                elif to is TaskStatus.FAILED:
                    # 判死那条也补 —— 与 `executor.py::_mark_failed` 两个分支
                    # 都写锚点同一个理由：日后的人工 retry 靠它续跑。
                    self._anchor_if_missing(task, fields)
            return frm

        saved, frm = await self._cas(
            task_id, expected_version, mutate, stale_before=stale_before
        )
        if on_committed is not None:
            # 状态已提交。即使事件写失败，执行器也要用这次认领的身份收尾。
            on_committed(saved)
        await self._append_event(
            task_id,
            "transition",
            note or f"{frm.value} → {to.value}",
            {"from": frm.value, "to": to.value, "stage": saved.stage},
        )
        return saved

    async def heartbeat(self, task_id: str) -> None:
        """续租。跨进程部署时，靠它 + sweep_stale 回收崩溃 worker 留下的僵尸任务。"""

        def mutate(task: Task) -> None:
            task.heartbeat_at = Time.now()

        await self._cas(task_id, None, mutate, bump=False)

    async def _renew_lease(
        self,
        task_id: str,
        worker_id: str,
        attempts: int,
        claim_version: int | None = None,
    ) -> None:
        """所有权检查参与每轮 CAS，旧尝试不能给接管者续租。"""

        def mutate(task: Task) -> None:
            if (
                not task.status.is_active
                or task.worker_id != worker_id
                or task.attempts != attempts
                or (claim_version is not None and task._claim_version != claim_version)
            ):
                raise TaskLeaseLost(task_id)
            if task.status is TaskStatus.CANCELLING:
                raise TaskCancelled(task_id)
            task.heartbeat_at = Time.now()

        await self._cas(task_id, None, mutate, bump=False)

    async def sweep_stale(self, lease: timedelta) -> list[str]:
        """回收心跳超时的任务：还有重试次数就退回排队，否则判失败。

        这段逻辑对内存/Redis/DB 完全一致 —— 正是它让 TaskStore 值得做成 ABC 而非 Protocol。

        注意：它是给**跨进程**部署兜底的（worker 崩了，没人再写心跳）。单进程模式下
        协程还活着，回收反而会造成一份任务两个执行者，所以单机不要挂这个定时器。

        CANCELLING 也要扫描。取消是协作式的：先把状态写成
        CANCELLING，再等 runner 走到 `ctx.checkpoint()` 自己退出并落 CANCELLED。
        worker 若在这中间死掉，那一步就永远不会发生 —— 任务卡在 CANCELLING，
        既不是终态、也没人再推进它，而它恰恰是**用户已经明确要求停掉**的任务。
        """
        now, revived = Time.now(), []
        for task in await self._stale_candidates(lease, now):
            try:
                await self._reclaim(task, lease)
            except (
                InvalidTransition,
                TaskNotFound,
                VersionConflict,
                TaskLeaseLost,
            ) as exc:
                # 竞态，不是错误：候选选出来之后、回收动手之前，worker 自己把
                # 任务推进到了终态（或它被删了）。回收本就是给"没人再推进它"
                # 的任务兜底，这里恰恰说明不需要兜底。
                #
                # `VersionConflict` 属于同一类，而且理由更强：`_reclaim` 不传
                # `expected_version`，`_cas` 会自己重试 `_CAS_RETRIES` 次；连撞
                # 这么多次只说明**有人正在密集地写这条任务**——也就是那个
                # worker 其实还活着（心跳晚了而已，比如 GC 停顿或网络抖动）。
                # 此时把它抢过来重排队，正是本模块反复警告的"一份任务两个
                # 执行者"。所以这里跳过不只是安全，是更正确。
                #
                # 关键在于**不能让它中断整轮扫描**。一个碰巧完成的任务若把异常
                # 抛出去，同一批里其余的僵尸任务一个都回收不到 —— 而扫描正是
                # 它们唯一的指望。下一轮很可能再撞上同样的竞态，于是僵尸任务
                # 一直躺着，日志里却只有一条看不出所以然的迁移错误。
                logger.debug(f"跳过 {task.task_id}：回收前状态已变（{exc!r}）")
                continue
            revived.append(task.task_id)
        return revived

    async def _reclaim(self, task: Task, lease: timedelta) -> None:
        """回收单个心跳超时的任务。竞态由调用方 `sweep_stale` 兜住。

        候选是旧快照，CAS 每轮必须复查状态、所有权和心跳；续跑锚点仍在
        transition 内按当前 stage 计算，不能从候选反推。
        """

        cutoff = Time.now() - lease

        def guard(current: Task) -> None:
            beat = current.heartbeat_at or current.started_at or current.updated_at
            if (
                current.status is not task.status
                or current.worker_id != task.worker_id
                or current.attempts != task.attempts
                or current._claim_version != task._claim_version
                or current.max_attempts != task.max_attempts
                or beat >= cutoff
            ):
                raise TaskLeaseLost(task.task_id)

        if task.status is TaskStatus.CANCELLING:
            # 用户要的是"停下来"，那就直接给他终态；重排队等于违背原意
            await self._transition_guarded(
                task.task_id,
                TaskStatus.CANCELLED,
                guard=guard,
                stale_before=cutoff,
                error=TaskError(
                    code="cancelled_lease_expired",
                    message="worker 在处理取消的过程中失联",
                ),
                note="租约过期（取消中）",
            )
            return

        err = TaskError(code="lease_expired", message="worker 心跳超时", retriable=True)
        nxt = (
            TaskStatus.PENDING
            if task.attempts < task.max_attempts
            else TaskStatus.FAILED
        )
        await self._transition_guarded(
            task.task_id,
            nxt,
            guard=guard,
            stale_before=cutoff,
            error=err,
            note="租约过期",
        )

    async def _stale_candidates(self, lease: timedelta, now: datetime) -> list[Task]:
        """所有心跳已超时的**活跃**任务。

        活跃 = RUNNING 或 CANCELLING，也就是 `TaskStatus.is_active` 的定义。
        分两次查是因为 `_query` 一次只收一个 status；这里任务量小（上限 1000），
        不值得为它给存储层加一个多状态查询原语。
        """
        candidates: list[Task] = []
        for status in (TaskStatus.RUNNING, TaskStatus.CANCELLING):
            for task in await self._query(status=status, limit=1000):
                beat = task.heartbeat_at or task.started_at or task.updated_at
                if now - beat > lease:
                    candidates.append(task)
        return candidates

    async def delete(self, task_id: str, *, force: bool = False) -> bool:
        """删除。原稿对 RUNNING 任务的行为是未定义的，这里显式规定：

        默认拒绝删在跑的任务（应先 `TaskService.cancel()` 等它停）；
        `force=True` 才允许硬删，此时执行器那边的协程会在下一个检查点自然消亡。
        """
        task = await self._load(task_id)
        if task is None:
            return False
        if task.status.is_active and not force:
            raise TaskBusy(
                f"任务 {task_id} 正在执行（{task.status.value}），请先取消或 force=True"
            )
        return await self._remove(task_id)

    # 阶段留痕
    async def enter_stage(self, task_id: str, stage: str, **fields: Any) -> Task:
        """进入新阶段：关掉上一条阶段记录，开一条新的。"""
        self._check_fields(fields)
        return await self._enter_stage_guarded(task_id, stage, **fields)

    async def _enter_stage_guarded(
        self,
        task_id: str,
        stage: str,
        *,
        guard: Callable[[Task], None] | None = None,
        **fields: Any,
    ) -> Task:
        self._check_fields(fields)

        def mutate(task: Task) -> None:
            if guard is not None:
                guard(task)
            self._close_stage(task, "succeeded")
            task.stage = stage
            task.stage_history.append(StageRecord(stage=stage, started_at=Time.now()))
            for k, v in fields.items():
                setattr(task, k, v)
            task.updated_at = Time.now()

        saved, _ = await self._cas(task_id, None, mutate)
        await self._append_event(
            task_id, "stage", f"进入阶段：{stage}", {"stage": stage}
        )
        return saved

    @staticmethod
    def _close_stage(task: Task, status: str) -> None:
        if task.stage_history and task.stage_history[-1].finished_at is None:
            rec = task.stage_history[-1]
            rec.finished_at = Time.now()
            rec.status = status

    @staticmethod
    def _anchor_if_missing(task: Task, fields: dict[str, Any]) -> None:
        """调用方没传 `resume_stage` 且库里为空时，补成当前 stage。

        传了（哪怕显式传 None）一律不动 —— 那是调用方在说"我知道该续到哪"。
        """
        if "resume_stage" not in fields and task.resume_stage is None:
            task.resume_stage = task.stage

    # 内部校验
    @staticmethod
    def _check_fields(fields: dict[str, Any]) -> None:
        bad = set(fields) & _IMMUTABLE
        if bad:
            raise ValueError(
                f"字段不可直接修改：{sorted(bad)}（status 请走 transition）"
            )
        unknown = set(fields) - FIELD_NAMES
        if unknown:
            raise ValueError(f"Task 没有这些字段：{sorted(unknown)}")

    @staticmethod
    def _check_version(task: Task, expected: int | None) -> None:
        if expected is not None and expected != task.version:
            raise VersionConflict(
                f"任务 {task.task_id} 版本 {task.version} ≠ 期望 {expected}"
            )
