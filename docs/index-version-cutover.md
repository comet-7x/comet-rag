# 索引版本切换与回滚

适用于服务生成的 PostgreSQL + Milvus 索引。依赖 revision 仓储迁移 `6c31f4e2a9d7`。省略版本开关时沿用原路径。显式关闭可使用以下 YAML。操作命令使用部署自身的认证和配置，请先在隔离副本演练。

```yaml
backends:
  index_versions: "off"
```

```text
任务认领 → 为 KB/source 预留 generation → 分批写不可复用的物理键 → READY
           → 在任务成功事务中验证认领和 generation → 提交任务结果与 active 指针
检索 → 从 PostgreSQL 读取该 KB 的 active 指针 → Milvus 按可见版本召回 → 复核指针
保留期结束 → 封存指定旧 manifest → 按该版本的物理键分批删除
```

逻辑 ID 为 `sha256(source_id:ordinal)`，重入库仍可用原引用。每次执行 indexing 都预留新 revision，写入 `v1:<revision_id>:<逻辑ID>`。同一 KB/source 中只有最后预留的合法认领可发布。所有批次收到完整回执后才能进入 READY。任务成功 CAS 与指针更新使用同一个短事务，取消、失去认领、事务回滚或未确认的写入会保留旧指针。中断的 staging/ready 数据始终隐藏，暂保留供排查。外部调用期间释放 SQL 连接。

检索在 Milvus 执行 ANN/BM25 和取 top-k 之前施加版本及用户过滤；混合检索共用同一组指针并复核。未切换来源继续读原记录。切换后的来源只读自己的已发布版本。查询按 KB 的物理 collection 隔离。可见性快照和谓词长度随该 KB 已切换来源数增长；在预期最大 KB 上测量 P95 延时及请求大小。查询超过后端上限或连续三次切换时向调用方返回错误。

## 开启写入

1. 在入口暂停 `POST /ingest` 和 `POST /tasks/{id}/retry`，停外部导入、直接删 ID 的客户端及回收作业。排干各 ARQ 道、延迟队列和在途作业；记录尚未完成的任务 ID、来源、元数据及可重放输入。查询 `SELECT task_id,status FROM tasks WHERE kind='ingest' AND status IN ('pending','running','cancelling')`，逐笔处理并等待原 worker 退出。停止旧 worker 后才清点输入。对仍在运行的直接写入方执行凭证隔离。
2. 备份 PostgreSQL、原始输入和 Milvus，验证可在隔离实例恢复。在强一致客户端逐 collection 核对来源、逻辑 ID、文本/块数，并执行 `query(collection_name, filter='id like "v1:%"', output_fields=['count(*)'], consistency_level='Strong')`。首次启用须为零，记录恢复点。校验已导入来源使用对应的 source_id，非标准主键不得占用版本前缀。既有不带 source_id 的外部记录会继续可见。若已有其他布局的 active manifest，先在隔离实例迁移并核对该布局；版本读取会明确拒绝混用。
3. 迁移数据库 `uv run alembic upgrade head`，所有查询 API 及 worker 部署新代码并设为 `read`。此时可检索历史内容，入库会明确失败。旧版读者会把 staging 和退休数据当作查询候选，必须排尽。若旧删除回执未知，其**已解析的旧键**可以迟到；任何仍可能重新枚举新键或按谓词删的旧客户端必须隔离。无法确认旧客户端排干时，从已验证快照恢复到新 Milvus 实例或新 collection prefix，旧凭证只允许访问原实例。
4. 将新 worker 和 API 的 `backends.index_versions` 切到 `write`。使用原来源 URI 及元数据提交代表性 `POST /ingest`，检查 `GET /tasks/{id}` 的成功结果和 `result.index_revision`，用 `POST /search` 对照基线的块身份及正文。恢复入口，再重放保存的失败/中断任务。对旧 ARQ 中 attempts 被重置的作业，等待对应的 job/result 去重键过期或使用新任务重放输入；保留原任务记录。读写模式均须覆盖所有流量。

## 回滚和回收

- 单来源内容回滚。先置为 `read` 并排干写入，记录当前 revision。运行 `COMET_RAG_CONFIG=./config.yaml uv run python -m comet_rag.composition.index_maintenance rollback KB SOURCE_ID CURRENT_REVISION`。CAS 仅恢复尚在保留期的直接前版；若该版已封存或来源再次切换，命令报错。用普通检索核对逻辑 ID 和文本。首次从 legacy 切换时无上一份版本 manifest，可用写入模式从已校验的原始输入重新发布。
- 回收。待确认所选版本的回滚窗口结束，运行 `COMET_RAG_CONFIG=./config.yaml uv run python -m comet_rag.composition.index_maintenance purge KB SOURCE_ID RETIRED_REVISION`。命令先写防复活墓碑，再按 manifest 子块数分批删除该版的确切物理键。丢失回执后用完全相同的参数重试；活动版本拒绝回收。默认保留 legacy 数据。失联写入留下的 staging/ready 版本需另行盘点。
- 回退到旧二进制。先暂停写入并导出自备份以来成功发布的每个来源、版本和可重放输入。保留当前数据库及 collection。用匹配的备份恢复到**隔离的独立实例**，在该实例上用旧版本重新入库切换以来的全部有效来源，逐来源比较逻辑 ID、块数、正文和检索结果后再切换流量。缺少可重放输入时继续用 `read` 提供已发布版本，保留备份和当前索引，直到具备无损恢复条件。直接把配置或二进制退回 `off` 会暴露历史和未发布向量。
