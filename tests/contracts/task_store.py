"""`TaskStore` 契约：任何实现都必须通过的一套测试。

用法——实现方只需提供 `store` fixture：

    class TestInMemoryTaskStore(TaskStoreContract):
        @pytest.fixture
        async def store(self):
            return InMemoryTaskStore()

`InMemoryTaskStore` 与将来的 `PostgresTaskStore` 跑**同一套**测试，
这是"换存储时行为不变"这句承诺唯一的兑现手段。口头约定做不到这一点：
CAS 语义、心跳不涨版本、租约回收这些规则散落在模板方法里，
换实现时最容易在不经意间破坏，而破坏后只在生产偶发。

契约只依赖 `TaskStore` 的公开 API，不碰任何实现细节。
"""

from __future__ import annotations

import asyncio
from datetime import timedelta
from typing import Any

import pytest

from comet_rag.core.time import Time
from comet_rag.tasks import (
    InProcessExecutor,
    InvalidTransition,
    Task,
    TaskBusy,
    TaskContext,
    TaskError,
    TaskEvent,
    TaskNotFound,
    TaskService,
    TaskStatus,
    TaskStore,
    VersionConflict,
)
from comet_rag.tasks.runner import Done, register, unregister
from comet_rag.tasks.store import TaskLeaseLost


class TaskStoreContract:
    async def test_atomic_save_rejects_old_generation_even_with_current_row_version(
        self, store: TaskStore
    ) -> None:
        task = await store.create(
            "claim-generation", context={"_executor_claim_version": "business"}
        )
        first = await store.transition(
            task.task_id, TaskStatus.RUNNING, worker_id="owner", attempts=1
        )
        await store.transition(task.task_id, TaskStatus.PENDING)
        current = await store.transition(
            task.task_id, TaskStatus.RUNNING, worker_id="owner", attempts=1
        )
        wrong = await store.require(task.task_id)
        assert (
            first._claim_version
            == first.version
            < current.version
            == current._claim_version
        )
        assert "_claim_version" not in current.public_view()
        for stale in (first._claim_version, None):
            wrong._claim_version = stale
            with pytest.raises(TaskLeaseLost):
                await store._save(wrong, expected_version=current.version, bump=False)
        with pytest.raises(TaskLeaseLost):
            await store._renew_lease(task.task_id, "owner", 1, first._claim_version)
        for name in ("_claim_version", "claim_version"):
            fields: dict[str, Any] = {name: first.version}
            with pytest.raises(ValueError):
                await store.update(task.task_id, **fields)
            with pytest.raises(ValueError):
                await store.enter_stage(task.task_id, "bad", **fields)
            with pytest.raises(ValueError):
                await store.transition(task.task_id, TaskStatus.RUNNING, **fields)
        assert await store.require(task.task_id) == current
        assert current.context == {"_executor_claim_version": "business"}

    @pytest.mark.parametrize(
        "shared", [True, False], ids=["same-instance", "same-label"]
    )
    @pytest.mark.parametrize("pause", ["claim-reply", "runner", "context-save"])
    async def test_retry_reset_fences_old_generation(
        self,
        store: TaskStore,
        monkeypatch: pytest.MonkeyPatch,
        shared: bool,
        pause: str,
    ) -> None:
        class ControlledExecutor(InProcessExecutor):
            async def submit(self, task_id: str, *, delay: float = 0.0) -> None:
                # 人工 retry 仍完成真实状态迁移，由测试决定投递的执行时刻。
                pass

        old = ControlledExecutor(store, worker_id="named")
        new = old if shared else ControlledExecutor(store, worker_id="named")
        paused, resume, entered, finish = (asyncio.Event() for _ in range(4))
        now = Time.now()
        monkeypatch.setattr(Time, "now", lambda: now)
        task = await store.create(
            "reset-generation", max_attempts=1, context={"business": 1}
        )
        save, append = store._save, store._append_event
        rejected = []
        event_failed = False

        async def stop_at_save(
            row: Task, expected_version: int, **options: Any
        ) -> Task:
            if pause == "context-save" and row.context.get("writer") == "old":
                paused.set()
                await resume.wait()
            saved = await save(row, expected_version, **options)
            if (
                pause == "claim-reply"
                and row.status is TaskStatus.RUNNING
                and not paused.is_set()
            ):
                paused.set()
                await resume.wait()
            return saved

        async def write_event(
            task_id: str,
            type: str,
            message: str = "",
            data: dict[str, Any] | None = None,
        ) -> TaskEvent:
            nonlocal event_failed
            if (
                pause == "claim-reply"
                and asyncio.current_task() is first_job
                and data
                and data.get("to") == "running"
            ):
                event_failed = True
                raise OSError("late claim event failed")
            return await append(task_id, type, message, data)

        @register("reset-generation")
        async def runner(ctx: TaskContext) -> Done:
            if pause != "claim-reply" and not paused.is_set():
                if pause == "runner":
                    paused.set()
                    await resume.wait()
                for operation in (
                    ctx.put(writer="old"),
                    ctx.enter_stage("old"),
                    ctx.report(message="old"),
                    ctx.checkpoint(),
                ):
                    try:
                        await operation
                    except TaskLeaseLost:
                        rejected.append(True)
                return Done(result="old")
            await ctx.put(writer="new")
            entered.set()
            await finish.wait()
            return Done(result="new")

        monkeypatch.setattr(store, "_save", stop_at_save)
        monkeypatch.setattr(store, "_append_event", write_event)
        first_job = asyncio.create_task(old.execute(task.task_id))
        second_job = None
        try:
            await asyncio.wait_for(paused.wait(), 2)
            now += timedelta(seconds=120)
            assert await store.sweep_stale(timedelta(seconds=90)) == [task.task_id]
            assert (await store.require(task.task_id)).status is TaskStatus.FAILED
            await TaskService(store, new).retry(task.task_id, reset_attempts=True)
            second_job = asyncio.create_task(new.execute(task.task_id))
            await asyncio.wait_for(entered.wait(), 2)
            fresh = await store.require(task.task_id)
            resume.set()
            await asyncio.wait_for(first_job, 2)
            assert await store.require(task.task_id) == fresh
            assert fresh.status is TaskStatus.RUNNING and fresh.attempts == 1
            assert fresh.context == {"business": 1, "writer": "new"}
            if pause == "claim-reply":
                assert event_failed
            else:
                assert len(rejected) == 4
            finish.set()
            await asyncio.wait_for(second_job, 2)
            done = await store.require(task.task_id)
            assert done.status is TaskStatus.SUCCEEDED and done.result == "new"
            assert done.context == fresh.context
            events = await store.events(task.task_id, after_seq=-100)
            assert [event.seq for event in events] == list(range(1, len(events) + 1))
        finally:
            resume.set()
            finish.set()
            await asyncio.gather(
                first_job, *([second_job] if second_job else []), return_exceptions=True
            )
            await old.shutdown()
            if new is not old:
                await new.shutdown()
            unregister("reset-generation")

    @pytest.mark.parametrize("successor", [None, "same-instance", "same-label"])
    async def test_claim_event_failure_only_finishes_its_own_claim(
        self, store: TaskStore, monkeypatch: pytest.MonkeyPatch, successor: str | None
    ) -> None:
        old = InProcessExecutor(store, worker_id="shared")
        new = (
            old
            if successor == "same-instance"
            else InProcessExecutor(store, worker_id="shared")
        )
        entered, release = asyncio.Event(), asyncio.Event()
        called = 0

        @register("partial-claim")
        async def runner(ctx: TaskContext) -> Done:
            nonlocal called
            called += 1
            entered.set()
            await release.wait()
            return Done(result="successor")

        task = await store.create("partial-claim")
        append = store._append_event
        next_job: asyncio.Task[None] | None = None
        armed = True

        async def fail_once(
            task_id: str,
            type: str,
            message: str = "",
            data: dict[str, Any] | None = None,
        ) -> TaskEvent:
            nonlocal next_job, armed
            if (
                armed
                and type == "transition"
                and data is not None
                and data["to"] == "running"
            ):
                armed = False
                if successor is not None:
                    await store.transition(task_id, TaskStatus.PENDING, attempts=0)
                    next_job = asyncio.create_task(new.execute(task_id))
                    await asyncio.wait_for(entered.wait(), 2)
                raise OSError("claim event failed")
            return await append(task_id, type, message, data)

        monkeypatch.setattr(store, "_append_event", fail_once)
        try:
            await old.execute(task.task_id)
            latest = await store.require(task.task_id)
            if successor is None:
                assert called == 0
                assert latest.status is TaskStatus.FAILED
                assert (
                    latest.error is not None
                    and latest.error.message == "claim event failed"
                )
                assert (await store.events(task.task_id))[-1].data["to"] == "failed"
            else:
                assert called == 1 and latest.status is TaskStatus.RUNNING
                release.set()
                assert next_job is not None
                await next_job
                assert (await store.require(task.task_id)).result == "successor"
        finally:
            release.set()
            if next_job is not None:
                await next_job
            await old.shutdown()
            if new is not old:
                await new.shutdown()
            unregister("partial-claim")

    async def test_plain_worker_id_from_legacy_task_can_be_reclaimed(
        self, store: TaskStore
    ) -> None:
        task = Task(
            task_id="legacy-plain-owner",
            kind="legacy-owner",
            status=TaskStatus.RUNNING,
            worker_id="named",
            attempts=1,
            max_attempts=2,
            context={"business": "untouched"},
            heartbeat_at=Time.now() - timedelta(minutes=5),
        )
        await store._insert(task)
        assert (await store.require(task.task_id))._claim_version is None
        executor = InProcessExecutor(store, worker_id="named")

        @register("legacy-owner")
        async def finish(ctx: TaskContext) -> Done:
            assert (await ctx.snapshot()).context == {"business": "untouched"}
            return Done(result="recovered")

        try:
            assert await store.sweep_stale(timedelta(seconds=90)) == [task.task_id]
            await executor.execute(task.task_id)
            done = await store.require(task.task_id)
            assert done.status is TaskStatus.SUCCEEDED and done.result == "recovered"
            assert done.attempts == 2 and done.worker_id == executor.worker_id
            assert done.context == {"business": "untouched"}
        finally:
            await executor.shutdown()
            unregister("legacy-owner")

    async def test_progress_save_preserves_renewal_after_its_read(
        self, store: TaskStore, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        task = await store.create("progress-race", max_attempts=2)
        await store.transition(
            task.task_id, TaskStatus.RUNNING, worker_id="live", attempts=1
        )
        stale = await store.update(
            task.task_id, heartbeat_at=Time.now() - timedelta(minutes=2)
        )
        save = store._save
        renewed = None

        async def interleave(
            candidate: Task, expected_version: int, **kwargs: Any
        ) -> Task:
            nonlocal renewed
            if candidate.message == "progress" and renewed is None:
                assert candidate.heartbeat_at == stale.heartbeat_at
                await store._renew_lease(task.task_id, "live", 1)
                renewed = (await store.require(task.task_id)).heartbeat_at
            return await save(candidate, expected_version, **kwargs)

        monkeypatch.setattr(store, "_save", interleave)
        await TaskContext(store, task.task_id, worker_id="live", attempts=1).report(
            message="progress"
        )
        latest = await store.require(task.task_id)
        assert renewed is not None and renewed != stale.heartbeat_at
        assert latest.heartbeat_at == renewed and latest.message == "progress"
        assert await store.sweep_stale(timedelta(seconds=90)) == []
        for status in (TaskStatus.PENDING, TaskStatus.RUNNING, TaskStatus.SUCCEEDED):
            saved = await store.transition(task.task_id, status)
            assert (saved.heartbeat_at is None) == (status is not TaskStatus.RUNNING)

    @pytest.mark.parametrize("method", ["update", "enter_stage", "transition"])
    async def test_internal_guard_is_not_a_public_task_field(
        self, store: TaskStore, method: str
    ) -> None:
        task = await store.create("invalid-field")
        with pytest.raises(ValueError, match="guard"):
            if method == "update":
                await store.update(task.task_id, guard=None)
            elif method == "enter_stage":
                await store.enter_stage(task.task_id, "ignored", guard=None)
            else:
                await store.transition(task.task_id, TaskStatus.RUNNING, guard=None)
        assert await store.require(task.task_id) == task

    async def test_guarded_transition_rechecks_owner_after_cas_conflict(
        self,
        store: TaskStore,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        task = await store.create("guarded", max_attempts=3)
        await store.transition(
            task.task_id, TaskStatus.RUNNING, worker_id="old", attempts=1
        )
        original_save = store._save
        replacement: Task | None = None

        async def racing(
            candidate: Task, expected_version: int, *, bump: bool = True, **options: Any
        ) -> Task:
            nonlocal replacement
            if candidate.status is TaskStatus.SUCCEEDED and replacement is None:
                replacement = await store.update(
                    task.task_id, worker_id="new", attempts=2
                )
            return await original_save(
                candidate, expected_version, bump=bump, **options
            )

        def guard(current: Task) -> None:
            if current.worker_id != "old" or current.attempts != 1:
                raise TaskLeaseLost(task.task_id)

        monkeypatch.setattr(store, "_save", racing)
        with pytest.raises(TaskLeaseLost):
            await store._transition_guarded(
                task.task_id, TaskStatus.SUCCEEDED, guard=guard, result="stale"
            )
        assert replacement is not None
        assert await store.require(task.task_id) == replacement
        assert not any(
            event.data.get("to") == "succeeded"
            for event in await store.events(task.task_id)
        )

    async def test_context_merge_keeps_concurrent_keys_after_cas_conflict(
        self,
        store: TaskStore,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        task = await store.create("context-merge", context={"original": True})
        original_save = store._save
        injected = False

        async def racing(
            candidate: Task, expected_version: int, *, bump: bool = True, **options: Any
        ) -> Task:
            nonlocal injected
            if not injected:
                injected = True
                await store.update(
                    task.task_id, context={"original": True, "peer": True}
                )
            return await original_save(
                candidate, expected_version, bump=bump, **options
            )

        monkeypatch.setattr(store, "_save", racing)
        await store._put_context(
            task.task_id, {"ours": True}, guard=lambda current: None
        )
        assert (await store.require(task.task_id)).context == {
            "original": True,
            "peer": True,
            "ours": True,
        }

    @pytest.mark.parametrize("renew", [True, False])
    async def test_reclaim_checks_lease_at_storage_write(
        self, store: TaskStore, monkeypatch: pytest.MonkeyPatch, renew: bool
    ) -> None:
        task = await store.create("lease-race", max_attempts=2)
        await store.transition(
            task.task_id, TaskStatus.RUNNING, worker_id="live", attempts=1
        )
        stale = await store.update(
            task.task_id, heartbeat_at=Time.now() - timedelta(minutes=5)
        )
        save = store._save
        reached_write = False

        async def interleave(
            candidate: Task, expected_version: int, **kwargs: Any
        ) -> Task:
            nonlocal reached_write
            if candidate.status is TaskStatus.PENDING:
                reached_write = True
                if renew:
                    await store._renew_lease(task.task_id, "live", 1)
                    renewed = await store.require(task.task_id)
                    assert renewed.version == stale.version
                    assert renewed.heartbeat_at != stale.heartbeat_at
            return await save(candidate, expected_version, **kwargs)

        monkeypatch.setattr(store, "_save", interleave)
        recovered = await store.sweep_stale(timedelta(seconds=90))
        assert reached_write
        latest = await store.require(task.task_id)
        if renew:
            assert recovered == []
            assert latest.status is TaskStatus.RUNNING
            assert latest.worker_id == "live"
            assert latest.heartbeat_at != stale.heartbeat_at
        else:
            assert recovered == [task.task_id]
            assert latest.status is TaskStatus.PENDING

    async def test_pending_cursor_is_exclusive_and_breaks_timestamp_ties(
        self, store: TaskStore
    ) -> None:
        now = Time.now()
        tasks = [await store.create("page", created_at=now) for _ in range(4)]
        ids = sorted((t.task_id for t in tasks), reverse=True)
        first = await store.list_pending_before(None, limit=2)
        assert [t.task_id for t in first] == ids[:2]
        await store.create("page", created_at=now + timedelta(seconds=1))
        second = await store.list_pending_before(
            limit=2,
            before=(first[-1].created_at, first[-1].task_id),
        )
        assert [t.task_id for t in second] == ids[2:]

    async def test_public_transition_rejects_internal_lease_cutoff(
        self, store: TaskStore
    ) -> None:
        task = await store.create("invalid-transition-field")
        with pytest.raises(ValueError, match="stale_before"):
            await store.transition(task.task_id, TaskStatus.RUNNING, stale_before=None)
        assert await store.require(task.task_id) == task

    async def test_reclaim_does_not_use_heartbeat_from_old_candidate(
        self,
        store: TaskStore,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        task = await store.create("healthy", max_attempts=3)
        await store.transition(
            task.task_id, TaskStatus.RUNNING, worker_id="healthy", attempts=1
        )
        await store.update(task.task_id, heartbeat_at=Time.now() - timedelta(minutes=5))
        original_query = store._stale_candidates
        healthy: Task | None = None

        async def racing(lease: timedelta, now: Any) -> list[Task]:
            nonlocal healthy
            candidates = await original_query(lease, now)
            await store.heartbeat(task.task_id)
            healthy = await store.require(task.task_id)
            return candidates

        monkeypatch.setattr(store, "_stale_candidates", racing)
        assert await store.sweep_stale(timedelta(seconds=90)) == []
        assert healthy is not None
        assert await store.require(task.task_id) == healthy

    """子类必须覆写 `store` fixture。类名不以 Test 开头，故本身不被收集。"""

    @pytest.fixture
    async def store(self) -> TaskStore:  # pragma: no cover - 由子类提供
        raise NotImplementedError("实现方必须提供 store fixture")

    # ── 创建与读取 ─────────────────────────────────────────────────────────

    async def test_create_then_get(self, store: TaskStore) -> None:
        task = await store.create("demo", request={"a": 1}, owner_id="u1")

        loaded = await store.require(task.task_id)
        assert loaded.task_id == task.task_id
        assert loaded.kind == "demo"
        assert loaded.request == {"a": 1}
        assert loaded.owner_id == "u1"
        assert loaded.status is TaskStatus.PENDING

    async def test_get_unknown_returns_none(self, store: TaskStore) -> None:
        assert await store.get("不存在") is None

    async def test_require_unknown_raises(self, store: TaskStore) -> None:
        with pytest.raises(TaskNotFound):
            await store.require("不存在")

    async def test_loaded_task_is_a_copy(self, store: TaskStore) -> None:
        """返回活对象会让调用方绕过 CAS 直接改库 —— 乐观锁就形同虚设了。"""
        task = await store.create("demo")

        detached = await store.require(task.task_id)
        detached.message = "偷偷改的"
        detached.context["x"] = 1

        fresh = await store.require(task.task_id)
        assert fresh.message == ""
        assert fresh.context == {}

    # ── 幂等 ───────────────────────────────────────────────────────────────

    async def test_idempotency_key_returns_existing(self, store: TaskStore) -> None:
        first = await store.create("demo", idempotency_key="k")
        again = await store.create("demo", idempotency_key="k")

        assert again.task_id == first.task_id
        assert len(await store.list_tasks(kind="demo")) == 1

    async def test_concurrent_idempotent_creates_return_one_task(
        self, store: TaskStore
    ) -> None:
        tasks = await asyncio.gather(
            *(store.create("demo", idempotency_key="same") for _ in range(12))
        )

        assert len({task.task_id for task in tasks}) == 1
        assert len(await store.list_tasks(kind="demo")) == 1
        events = await store.events(tasks[0].task_id)
        assert [event.type for event in events].count("created") == 1

    async def test_idempotency_key_is_scoped_by_kind(self, store: TaskStore) -> None:
        a = await store.create("demo", idempotency_key="k")
        b = await store.create("other", idempotency_key="k")

        assert a.task_id != b.task_id

    async def test_no_idempotency_key_always_creates(self, store: TaskStore) -> None:
        a = await store.create("demo")
        b = await store.create("demo")

        assert a.task_id != b.task_id

    # ── 查询 ───────────────────────────────────────────────────────────────

    async def test_list_filters_by_kind_and_owner(self, store: TaskStore) -> None:
        await store.create("a", owner_id="u1")
        await store.create("a", owner_id="u2")
        await store.create("b", owner_id="u1")

        assert len(await store.list_tasks(kind="a")) == 2
        assert len(await store.list_tasks(owner_id="u1")) == 2
        assert len(await store.list_tasks(kind="a", owner_id="u1")) == 1

    async def test_list_filters_by_status(self, store: TaskStore) -> None:
        running = await store.create("a")
        await store.create("a")
        await store.transition(running.task_id, TaskStatus.RUNNING)

        pending = await store.list_tasks(status=TaskStatus.PENDING)
        assert [t.task_id for t in pending] == [
            t.task_id for t in pending if t.status is TaskStatus.PENDING
        ]
        assert len(await store.list_tasks(status=TaskStatus.RUNNING)) == 1

    async def test_list_paginates(self, store: TaskStore) -> None:
        for _ in range(5):
            await store.create("a")

        assert len(await store.list_tasks(kind="a", limit=2)) == 2
        assert len(await store.list_tasks(kind="a", limit=2, offset=4)) == 1
        assert len(await store.list_tasks(kind="a", limit=10, offset=5)) == 0

    # ── 更新与乐观锁 ───────────────────────────────────────────────────────

    async def test_update_changes_field_and_bumps_version(
        self, store: TaskStore
    ) -> None:
        task = await store.create("demo")
        before = task.version

        updated = await store.update(task.task_id, message="进行中", progress=0.5)

        assert updated.message == "进行中"
        assert updated.progress == 0.5
        assert updated.version == before + 1

    async def test_update_rejects_immutable_fields(self, store: TaskStore) -> None:
        task = await store.create("demo")

        # 不含 task_id：它是 update() 的位置参数，作为字段传会撞成 TypeError，
        # 压根到不了 _check_fields。签名本身已经挡住了。
        cases: dict[str, Any] = {
            "kind": "别的",
            "version": 99,
            "created_at": Time.now(),
            "status": TaskStatus.RUNNING,
        }
        for field, value in cases.items():
            with pytest.raises(ValueError):
                await store.update(task.task_id, **{field: value})

    async def test_update_rejects_unknown_field(self, store: TaskStore) -> None:
        """`slots=True` 之外的第二道防线：拼错字段名当场报错而非静默丢弃。"""
        task = await store.create("demo")

        with pytest.raises(ValueError, match="没有这些字段"):
            await store.update(task.task_id, reslut="拼错了")

    async def test_stale_expected_version_conflicts(self, store: TaskStore) -> None:
        task = await store.create("demo")
        stale = task.version
        await store.update(task.task_id, message="别人先写了")

        with pytest.raises(VersionConflict):
            await store.update(task.task_id, message="我", expected_version=stale)

    async def test_concurrent_cas_exactly_one_wins(self, store: TaskStore) -> None:
        task = await store.create("demo")
        version = task.version

        async def write(n: int) -> None:
            await store.update(task.task_id, message=f"w{n}", expected_version=version)

        results = await asyncio.gather(
            *(write(i) for i in range(10)), return_exceptions=True
        )

        winners = [r for r in results if not isinstance(r, BaseException)]
        conflicts = [r for r in results if isinstance(r, VersionConflict)]
        assert len(winners) == 1
        assert len(conflicts) == 9

    # ── 状态迁移 ───────────────────────────────────────────────────────────

    async def test_transition_enforces_state_machine(self, store: TaskStore) -> None:
        task = await store.create("demo")

        with pytest.raises(InvalidTransition):
            await store.transition(task.task_id, TaskStatus.SUCCEEDED)

    async def test_transition_to_running_sets_timestamps(
        self, store: TaskStore
    ) -> None:
        task = await store.create("demo")

        running = await store.transition(task.task_id, TaskStatus.RUNNING)

        assert running.started_at is not None
        assert running.heartbeat_at is not None
        assert running.finished_at is None

    async def test_transition_to_succeeded_finalizes(self, store: TaskStore) -> None:
        task = await store.create("demo")
        await store.transition(task.task_id, TaskStatus.RUNNING)

        done = await store.transition(task.task_id, TaskStatus.SUCCEEDED)

        assert done.finished_at is not None
        assert done.heartbeat_at is None
        assert done.progress == 1.0

    async def test_requeue_clears_worker_and_finish_time(
        self, store: TaskStore
    ) -> None:
        task = await store.create("demo", max_attempts=2)
        await store.transition(task.task_id, TaskStatus.RUNNING, worker_id="w1")

        requeued = await store.transition(task.task_id, TaskStatus.PENDING)

        assert requeued.worker_id is None
        assert requeued.finished_at is None
        assert requeued.heartbeat_at is None

    async def test_failed_can_be_reopened(self, store: TaskStore) -> None:
        task = await store.create("demo")
        await store.transition(task.task_id, TaskStatus.RUNNING)
        await store.transition(task.task_id, TaskStatus.FAILED)

        reopened = await store.transition(task.task_id, TaskStatus.PENDING)
        assert reopened.status is TaskStatus.PENDING

    async def test_terminal_states_are_dead_ends(self, store: TaskStore) -> None:
        """SUCCEEDED / CANCELLED 不可再迁出（FAILED 是唯一例外，见上一个用例）。

        注意到达 CANCELLED 必须经 CANCELLING —— 取消是协作式的，
        RUNNING 不能直接跳 CANCELLED，因为那一刻 runner 其实还在跑。
        """
        # SUCCEEDED
        a = await store.create("demo")
        await store.transition(a.task_id, TaskStatus.RUNNING)
        await store.transition(a.task_id, TaskStatus.SUCCEEDED)
        with pytest.raises(InvalidTransition):
            await store.transition(a.task_id, TaskStatus.RUNNING)

        # CANCELLED
        b = await store.create("demo")
        await store.transition(b.task_id, TaskStatus.RUNNING)
        await store.transition(b.task_id, TaskStatus.CANCELLING)
        await store.transition(b.task_id, TaskStatus.CANCELLED)
        with pytest.raises(InvalidTransition):
            await store.transition(b.task_id, TaskStatus.RUNNING)

    # ── 阶段留痕 ───────────────────────────────────────────────────────────

    async def test_enter_stage_opens_and_closes_records(self, store: TaskStore) -> None:
        task = await store.create("demo")
        await store.enter_stage(task.task_id, "one")
        await store.enter_stage(task.task_id, "two")

        history = (await store.require(task.task_id)).stage_history
        assert [r.stage for r in history] == ["one", "two"]
        assert history[0].finished_at is not None
        assert history[0].status == "succeeded"
        assert history[1].finished_at is None

    async def test_requeue_with_error_closes_stage_as_failed(
        self, store: TaskStore
    ) -> None:
        """失败那次的留痕必须记 failed，否则续跑时会被 enter_stage 关成 succeeded。"""
        task = await store.create("demo", max_attempts=2)
        await store.transition(task.task_id, TaskStatus.RUNNING)
        await store.enter_stage(task.task_id, "embedding")

        from comet_rag.tasks import TaskError

        await store.transition(
            task.task_id,
            TaskStatus.PENDING,
            error=TaskError(code="boom", message="上游 503", retriable=True),
        )

        history = (await store.require(task.task_id)).stage_history
        assert history[-1].status == "failed"
        assert history[-1].finished_at is not None

    # ── 事件流 ─────────────────────────────────────────────────────────────

    async def test_events_are_sequential(self, store: TaskStore) -> None:
        task = await store.create("demo")
        await store.transition(task.task_id, TaskStatus.RUNNING)
        await store.enter_stage(task.task_id, "one")

        events = await store.events(task.task_id)
        assert [e.seq for e in events] == list(range(1, len(events) + 1))
        assert events[0].type == "created"

    async def test_events_after_seq_filters(self, store: TaskStore) -> None:
        task = await store.create("demo")
        await store.transition(task.task_id, TaskStatus.RUNNING)

        events = await store.events(task.task_id)
        tail = await store.events(task.task_id, after_seq=events[0].seq)
        assert all(e.seq > events[0].seq for e in tail)
        assert len(tail) == len(events) - 1

    async def test_events_are_scoped_per_task(self, store: TaskStore) -> None:
        a = await store.create("demo")
        b = await store.create("demo")

        assert all(e.task_id == a.task_id for e in await store.events(a.task_id))
        assert all(e.task_id == b.task_id for e in await store.events(b.task_id))

    # ── 心跳与租约 ─────────────────────────────────────────────────────────

    async def test_heartbeat_does_not_bump_version(self, store: TaskStore) -> None:
        """心跳几秒一次，若涨版本会把所有 runner 的 expected_version 撞失效，
        乐观锁退化成「不停重试」。语义上心跳不是任务状态的变更。"""
        task = await store.create("demo")
        await store.transition(task.task_id, TaskStatus.RUNNING)
        before = (await store.require(task.task_id)).version

        await store.heartbeat(task.task_id)

        assert (await store.require(task.task_id)).version == before

    async def test_heartbeat_advances_timestamp(self, store: TaskStore) -> None:
        task = await store.create("demo")
        await store.transition(task.task_id, TaskStatus.RUNNING)
        await store.update(task.task_id, heartbeat_at=Time.now() - timedelta(minutes=1))
        old = (await store.require(task.task_id)).heartbeat_at

        await store.heartbeat(task.task_id)

        new = (await store.require(task.task_id)).heartbeat_at
        assert old is not None and new is not None and new > old

    async def test_owned_renewal_preserves_version_and_context(
        self, store: TaskStore
    ) -> None:
        task = await store.create("demo", context={"checkpoint": "saved"})
        await store.transition(
            task.task_id, TaskStatus.RUNNING, worker_id="owner", attempts=1
        )
        before = await store.update(
            task.task_id, heartbeat_at=Time.now() - timedelta(minutes=1)
        )

        await store._renew_lease(task.task_id, "owner", 1)

        current = await store.require(task.task_id)
        assert current.version == before.version
        assert current.context == {"checkpoint": "saved"}
        assert current.heartbeat_at is not None
        assert before.heartbeat_at is not None
        assert current.heartbeat_at > before.heartbeat_at

    @pytest.mark.parametrize(("worker_id", "attempts"), [("other", 1), ("owner", 2)])
    async def test_owned_renewal_rejects_stale_attempt(
        self, store: TaskStore, worker_id: str, attempts: int
    ) -> None:
        task = await store.create("demo")
        before = await store.transition(
            task.task_id, TaskStatus.RUNNING, worker_id=worker_id, attempts=attempts
        )

        with pytest.raises(TaskLeaseLost):
            await store._renew_lease(task.task_id, "owner", 1)

        current = await store.require(task.task_id)
        assert current.version == before.version
        assert current.heartbeat_at == before.heartbeat_at

    @pytest.mark.parametrize("status", [TaskStatus.PENDING, TaskStatus.SUCCEEDED])
    async def test_owned_renewal_rejects_inactive_task(
        self, store: TaskStore, status: TaskStatus
    ) -> None:
        task = await store.create("demo")
        await store.transition(
            task.task_id, TaskStatus.RUNNING, worker_id="owner", attempts=1
        )
        await store.transition(task.task_id, status)

        with pytest.raises(TaskLeaseLost):
            await store._renew_lease(task.task_id, "owner", 1)

        assert (await store.require(task.task_id)).heartbeat_at is None

    async def test_owned_renewal_rechecks_owner_after_cas_conflict(
        self, store: TaskStore
    ) -> None:
        task = await store.create("demo")
        await store.transition(
            task.task_id, TaskStatus.RUNNING, worker_id="owner", attempts=1
        )
        original_save = store._save
        raced = False

        async def takeover(
            candidate: Task, expected_version: int, *, bump: bool = True, **options: Any
        ) -> Task:
            nonlocal raced
            if not raced and not bump:
                raced = True
                await store.update(task.task_id, worker_id="replacement")
            return await original_save(
                candidate, expected_version, bump=bump, **options
            )

        store._save = takeover  # type: ignore[method-assign]
        try:
            with pytest.raises(TaskLeaseLost):
                await store._renew_lease(task.task_id, "owner", 1)
        finally:
            store._save = original_save  # type: ignore[method-assign]
        assert raced
        assert (await store.require(task.task_id)).worker_id == "replacement"

    async def test_loaded_task_is_isolated_from_the_store(
        self, store: TaskStore
    ) -> None:
        """**读出来的任务必须是独立副本，改它不能改到库里。**

        乐观锁守的是 `_save`。如果 `get()` 返回的对象与库里共享同一个 dict，
        那么 `task.request["x"] = 1` 压根不经过 `_save` —— version 不涨、
        不留事件、其他持有者手上的快照当场与库不一致，而 CAS 一无所知。

        `request` / `result` 声明成 `Any`，实际装的几乎总是 dict，是最容易被
        顺手改一下的两个字段；`context` 的嵌套值同理（浅拷贝挡不住）。
        """
        task = await store.create(
            "demo",
            request={"kb_id": "demo", "nested": {"deep": 1}},
            context={"chunks": ["a", "b"]},
            result={"written": 0},
        )

        await store.update(
            task.task_id, error=TaskError(code="boom", message="原始信息")
        )
        before = await store.require(task.task_id)

        borrowed = await store.require(task.task_id)
        borrowed.request["kb_id"] = "篡改"
        borrowed.request["nested"]["deep"] = 999
        borrowed.context["chunks"].append("偷加的")
        borrowed.result["written"] = 999
        assert borrowed.error is not None
        borrowed.error.message = "篡改"  # TaskError 不是 frozen 的

        fresh = await store.require(task.task_id)
        assert fresh.request == {"kb_id": "demo", "nested": {"deep": 1}}
        assert fresh.context == {"chunks": ["a", "b"]}
        assert fresh.result == {"written": 0}
        assert fresh.error is not None and fresh.error.message == "原始信息"
        assert fresh.version == before.version, "库根本不该发生写入"

    async def test_sweep_requeues_zombie_with_attempts_left(
        self, store: TaskStore
    ) -> None:
        task = await store.create("demo", max_attempts=2)
        await store.transition(
            task.task_id, TaskStatus.RUNNING, attempts=1, worker_id="dead"
        )
        await store.update(task.task_id, heartbeat_at=Time.now() - timedelta(minutes=5))

        revived = await store.sweep_stale(lease=timedelta(seconds=30))

        assert revived == [task.task_id]
        recovered = await store.require(task.task_id)
        assert recovered.status is TaskStatus.PENDING
        assert recovered.error is not None
        assert recovered.error.code == "lease_expired"

    async def test_sweep_fails_zombie_without_attempts_left(
        self, store: TaskStore
    ) -> None:
        task = await store.create("demo", max_attempts=1)
        await store.transition(
            task.task_id, TaskStatus.RUNNING, attempts=1, worker_id="dead"
        )
        await store.update(task.task_id, heartbeat_at=Time.now() - timedelta(minutes=5))

        await store.sweep_stale(lease=timedelta(seconds=30))

        assert (await store.require(task.task_id)).status is TaskStatus.FAILED

    async def test_sweep_anchors_resume_stage_at_the_crashed_stage(
        self, store: TaskStore
    ) -> None:
        """崩溃回收必须留下续跑锚点，否则多阶段任务被迫从头重跑。

        执行器在**可重试失败**时会写 `resume_stage = task.stage`，但 worker 被
        kill -9 时那段代码没机会跑，回收是这条任务唯一的收尾者。锚点为空时
        `StagePipeline` 会从第 0 个阶段起跑 —— 重新下载、重新解析，而这些产出
        其实还在 `context` 里躺着。
        """
        task = await store.create("ingest", max_attempts=3)
        await store.transition(task.task_id, TaskStatus.RUNNING, worker_id="dead")
        await store.enter_stage(task.task_id, "extracting")
        await store.enter_stage(task.task_id, "chunking")
        await store.update(task.task_id, heartbeat_at=Time.now() - timedelta(minutes=5))

        assert (await store.require(task.task_id)).resume_stage is None, (
            "前置条件：崩溃前还没有人写过锚点"
        )

        revived = await store.sweep_stale(lease=timedelta(seconds=30))

        assert revived == [task.task_id]
        recovered = await store.require(task.task_id)
        assert recovered.status is TaskStatus.PENDING
        assert recovered.resume_stage == "chunking", (
            "回收没留锚点，续跑会退回 extracting 重新下载解析一遍"
        )

    async def test_sweep_anchors_resume_stage_even_when_judged_dead(
        self, store: TaskStore
    ) -> None:
        """重试次数耗尽而判死的那条路也要留锚点 —— 给日后的**人工 retry** 用。

        与 `executor.py::_mark_failed` 两个分支都写锚点是同一个理由：
        `TaskService.retry()` 默认续跑，锚点丢了它就只能从头再来。
        """
        task = await store.create("ingest", max_attempts=1)
        await store.transition(
            task.task_id, TaskStatus.RUNNING, attempts=1, worker_id="dead"
        )
        await store.enter_stage(task.task_id, "indexing")
        await store.update(task.task_id, heartbeat_at=Time.now() - timedelta(minutes=5))

        await store.sweep_stale(lease=timedelta(seconds=30))

        recovered = await store.require(task.task_id)
        assert recovered.status is TaskStatus.FAILED
        assert recovered.resume_stage == "indexing"

    async def test_sweep_never_rewinds_an_existing_resume_anchor(
        self, store: TaskStore
    ) -> None:
        """**已有的锚点不许被 `stage` 覆盖。**

        这条守的是移交路上一个很窄但真实的窗口：`StagePipeline` 在
        `enter_stage` **之前**就返回 `Handoff`（否则会留下一条本 worker 根本
        没执行过的阶段记录），于是任务退回队列时 `resume_stage="indexing"` 而
        `stage` 仍是上一阶段的 "chunking" —— `stage` 只由 `enter_stage` 改写，
        跨 transition 会一直留着旧值。

        目标 worker 若在认领之后、走到 `enter_stage` 之前崩掉，天真的
        `resume_stage = task.stage` 会把锚点从 indexing 拨回 chunking，
        白跑一整个阶段。方向恰好和这个机制想省的事相反。
        """
        task = await store.create("ingest", max_attempts=3)
        await store.transition(task.task_id, TaskStatus.RUNNING, worker_id="cpu-1")
        await store.enter_stage(task.task_id, "chunking")
        # 移交：退回 PENDING 并把锚点指向下一阶段，此时 stage 仍停在 chunking
        await store.transition(
            task.task_id, TaskStatus.PENDING, resume_stage="indexing"
        )
        handed_off = await store.require(task.task_id)
        assert (handed_off.resume_stage, handed_off.stage) == (
            "indexing",
            "chunking",
        ), "前置条件：移交后锚点比 stage 靠前"

        # io 道的 worker 认领后立刻崩了，没来得及 enter_stage("indexing")
        await store.transition(task.task_id, TaskStatus.RUNNING, worker_id="io-1")
        await store.update(task.task_id, heartbeat_at=Time.now() - timedelta(minutes=5))

        await store.sweep_stale(lease=timedelta(seconds=30))

        recovered = await store.require(task.task_id)
        assert recovered.status is TaskStatus.PENDING
        assert recovered.resume_stage == "indexing", (
            "回收把锚点拨回了陈旧的 stage，chunking 会被白跑一遍"
        )

    async def test_sweep_anchors_from_fresh_state_after_stage_change(
        self, store: TaskStore
    ) -> None:
        """候选查询后、回收动手前，worker 又推进了一个阶段 —— 锚点按重读后的状态写。

        候选是查询时刻的旧快照。若回收拿旧快照算锚点，就会把锚点写回上一
        个阶段，续跑白跑一整段。所以锚点的计算必须发生在 CAS 重读**之后**
        （模板方法内），而不是拿 `_stale_candidates` 返回的对象。
        """
        task = await store.create("ingest", max_attempts=3)
        await store.transition(task.task_id, TaskStatus.RUNNING, worker_id="slow")
        await store.enter_stage(task.task_id, "extracting")
        await store.enter_stage(task.task_id, "chunking")
        await store.update(task.task_id, heartbeat_at=Time.now() - timedelta(minutes=5))

        # 模拟"worker 其实活着、心跳只是晚了"：候选查出来之后，它又进了下一阶段
        original = store._stale_candidates  # noqa: SLF001

        async def racing(lease: timedelta, now: Any) -> list[Task]:
            candidates = await original(lease, now)
            await store.enter_stage(task.task_id, "indexing")
            return candidates

        store._stale_candidates = racing  # type: ignore[method-assign]  # noqa: SLF001
        try:
            revived = await store.sweep_stale(lease=timedelta(seconds=30))
        finally:
            store._stale_candidates = original  # type: ignore[method-assign]  # noqa: SLF001

        assert revived == [task.task_id]
        recovered = await store.require(task.task_id)
        assert recovered.status is TaskStatus.PENDING
        assert recovered.resume_stage == "indexing", (
            "锚点算自候选查询的旧快照，写回了 chunking，续跑会白跑一个阶段"
        )

    async def test_one_racing_task_does_not_abort_the_whole_sweep(
        self, store: TaskStore
    ) -> None:
        """**一个碰巧完成的任务，不能让同批僵尸任务全都收不回来。**

        回收是协作式的：先查出心跳超时的候选，再逐个改状态。这中间存在真实
        窗口 —— worker 可能正好在这一刻把任务做完。此时对它做
        `running → pending` 是非法迁移。

        如果这个异常抛出去，同一批里排在后面的僵尸任务**一个都不会被处理**，
        而扫描正是它们唯一的指望；下一轮很可能再撞上同样的竞态。所以竞态
        必须按"跳过这一个"处理，而不是"中断这一轮"。
        """
        zombies = []
        for i in range(3):
            task = await store.create(f"z{i}", max_attempts=2)
            await store.transition(task.task_id, TaskStatus.RUNNING, worker_id="dead")
            await store.update(
                task.task_id, heartbeat_at=Time.now() - timedelta(minutes=5)
            )
            zombies.append(task.task_id)

        # 模拟竞态：候选选出来之后、回收动手之前，其中一个自己跑完了。
        # 不假设候选顺序（`_query` 按 created_at 倒序），记下真正抢先的那个。
        original = store._stale_candidates  # noqa: SLF001
        raced: list[str] = []

        async def racing(lease: timedelta, now: Any) -> list[Task]:
            candidates = await original(lease, now)
            await store.transition(candidates[0].task_id, TaskStatus.SUCCEEDED)
            raced.append(candidates[0].task_id)
            return candidates

        store._stale_candidates = racing  # type: ignore[method-assign]  # noqa: SLF001
        try:
            revived = await store.sweep_stale(lease=timedelta(seconds=30))
        finally:
            store._stale_candidates = original  # type: ignore[method-assign]  # noqa: SLF001

        assert len(raced) == 1
        assert (await store.require(raced[0])).status is TaskStatus.SUCCEEDED, (
            "抢先完成的那个不该被回收改写"
        )
        assert raced[0] not in revived

        others = [task_id for task_id in zombies if task_id != raced[0]]
        assert len(others) == 2
        for task_id in others:
            assert task_id in revived, "同批里的其余僵尸任务被漏掉了"
            assert (await store.require(task_id)).status is TaskStatus.PENDING

    async def test_persistent_version_conflict_does_not_abort_the_sweep(
        self, store: TaskStore
    ) -> None:
        """**别人一直在写的那条任务，跳过它，别停下整轮。**

        `_reclaim` 不传 `expected_version`，`_cas` 会自己重试若干次；连撞这么
        多次只说明有人正在密集地写这条任务 —— 也就是那个 worker 其实还活着
        （心跳晚了而已）。此时把它抢过来重排队正是"一份任务两个执行者"。

        所以它必须被**跳过**，而不是让异常冒出来把同批其余僵尸任务一起拖死。
        """
        zombies = []
        for i in range(3):
            task = await store.create(f"v{i}", max_attempts=2)
            await store.transition(task.task_id, TaskStatus.RUNNING, worker_id="dead")
            await store.update(
                task.task_id, heartbeat_at=Time.now() - timedelta(minutes=5)
            )
            zombies.append(task.task_id)

        # 让其中一条在回收期间被"另一个写入者"持续顶掉版本号
        victim = zombies[0]
        original_save = store._save  # noqa: SLF001

        async def contended(task: Task, expected_version: int, **kwargs: Any) -> Task:
            if task.task_id == victim:
                await original_save(
                    await store.require(victim), expected_version, **kwargs
                )
            return await original_save(task, expected_version, **kwargs)

        store._save = contended  # type: ignore[method-assign]  # noqa: SLF001
        try:
            revived = await store.sweep_stale(lease=timedelta(seconds=30))
        finally:
            store._save = original_save  # type: ignore[method-assign]  # noqa: SLF001

        assert victim not in revived, "被持续写入的任务不该被抢走"
        assert (await store.require(victim)).status is TaskStatus.RUNNING

        for task_id in zombies[1:]:
            assert task_id in revived, "同批其余僵尸任务被这条竞态拖死了"
            assert (await store.require(task_id)).status is TaskStatus.PENDING

    async def test_sweep_leaves_live_tasks_alone(self, store: TaskStore) -> None:
        """误回收会造成一份任务两个执行者 —— 比不回收更糟。"""
        task = await store.create("demo", max_attempts=2)
        await store.transition(task.task_id, TaskStatus.RUNNING, worker_id="alive")

        assert await store.sweep_stale(lease=timedelta(seconds=30)) == []
        assert (await store.require(task.task_id)).status is TaskStatus.RUNNING

    async def test_sweep_ignores_non_running_tasks(self, store: TaskStore) -> None:
        task = await store.create("demo", max_attempts=2)
        await store.update(task.task_id, heartbeat_at=Time.now() - timedelta(minutes=5))

        assert await store.sweep_stale(lease=timedelta(seconds=30)) == []

    async def test_sweep_finalizes_stale_cancelling_tasks(
        self, store: TaskStore
    ) -> None:
        """**CANCELLING 也必须被回收**（PR 评审 #2 指出的缺口）。

        取消是协作式的：先写 CANCELLING，再等 runner 走到 `ctx.checkpoint()`
        自己退出并落 CANCELLED。worker 若在这中间死掉，那一步永远不会发生 ——
        任务卡在 CANCELLING：既不是终态、没人再推进、也不会被回收，
        而它恰恰是**用户已经明确要求停掉**的那一个。
        """
        task = await store.create("demo", max_attempts=3)
        await store.transition(task.task_id, TaskStatus.RUNNING, worker_id="dead")
        await store.transition(task.task_id, TaskStatus.CANCELLING)
        await store.update(task.task_id, heartbeat_at=Time.now() - timedelta(minutes=5))

        revived = await store.sweep_stale(lease=timedelta(seconds=30))

        assert revived == [task.task_id], "卡在 CANCELLING 的任务没被回收"
        done = await store.require(task.task_id)
        # 直接给终态而不是重排队：用户要的是"停下来"，重跑等于违背原意
        assert done.status is TaskStatus.CANCELLED
        assert done.finished_at is not None
        assert done.error is not None
        assert done.error.code == "cancelled_lease_expired"

    async def test_sweep_leaves_live_cancelling_tasks_alone(
        self, store: TaskStore
    ) -> None:
        """心跳正常的 CANCELLING 说明 runner 还活着，正在往检查点走。"""
        task = await store.create("demo", max_attempts=3)
        await store.transition(task.task_id, TaskStatus.RUNNING, worker_id="alive")
        await store.transition(task.task_id, TaskStatus.CANCELLING)

        assert await store.sweep_stale(lease=timedelta(seconds=30)) == []
        assert (await store.require(task.task_id)).status is TaskStatus.CANCELLING

    # ── 删除 ───────────────────────────────────────────────────────────────

    async def test_delete_idle_task(self, store: TaskStore) -> None:
        task = await store.create("demo")

        assert await store.delete(task.task_id) is True
        assert await store.get(task.task_id) is None

    async def test_delete_unknown_returns_false(self, store: TaskStore) -> None:
        assert await store.delete("不存在") is False

    async def test_delete_running_task_is_refused(self, store: TaskStore) -> None:
        task = await store.create("demo")
        await store.transition(task.task_id, TaskStatus.RUNNING)

        with pytest.raises(TaskBusy):
            await store.delete(task.task_id)

    async def test_force_delete_running_task(self, store: TaskStore) -> None:
        task = await store.create("demo")
        await store.transition(task.task_id, TaskStatus.RUNNING)

        assert await store.delete(task.task_id, force=True) is True
        assert await store.get(task.task_id) is None

    # ── 序列化 ─────────────────────────────────────────────────────────────

    async def test_round_trip_is_lossless(self, store: TaskStore) -> None:
        """跨进程恢复的前提。任何实现落库时都要过这一关。"""
        task = await store.create("demo", request={"topic": "x"}, max_attempts=3)
        await store.transition(task.task_id, TaskStatus.RUNNING, worker_id="w1")
        await store.enter_stage(task.task_id, "one")
        await store.update(task.task_id, context={"n": 1}, progress=0.3)

        fresh = await store.require(task.task_id)
        assert Task.from_dict(fresh.to_dict()) == fresh
