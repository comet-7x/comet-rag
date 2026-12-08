"""服务索引的物理键、可见版本快照和发布事务边界。"""

from __future__ import annotations

import hashlib
from typing import Any, Protocol

from comet_rag.ports.document_store import (
    RevisionDraft,
    RevisionKey,
    StoredRevision,
)


def logical_chunk_id(source_id: str, ordinal: int) -> str:
    return hashlib.sha256(f"{source_id}:{ordinal}".encode()).hexdigest()


def physical_chunk_id(key: RevisionKey, ordinal: int) -> str:
    return f"v1:{key.revision_id}:{logical_chunk_id(key.source_id, ordinal)}"


class PublishedFilter(dict[str, Any]):
    """调用方的元数据条件加上同一轮召回共享的来源发布指针。"""

    def __init__(self, metadata: dict[str, Any] | None, active: dict[str, str]) -> None:
        super().__init__(metadata or {})
        self.active = active


class PublishedIndex(Protocol):
    async def areserve_for_claim(
        self, draft: RevisionDraft, claim_version: int
    ) -> StoredRevision: ...
    async def amark_ready(self, revision: RevisionKey) -> StoredRevision: ...
    async def aactive_sources(self, kb_id: str) -> dict[str, str]: ...
