"""版本化索引的可见性复核，共用于统计和召回。"""

from __future__ import annotations

from collections.abc import Awaitable, Callable

from comet_rag.ports import Filter
from comet_rag.ports.published_index import PublishedFilter, PublishedIndex


async def read_published[T](
    index: PublishedIndex,
    kb_id: str,
    metadata: Filter | None,
    read: Callable[[PublishedFilter], Awaitable[T]],
) -> T:
    # Milvus 读取时来源可能已切换且旧块已回收。只有前后指针相同才接纳结果。
    active = await index.aactive_sources(kb_id)
    for _ in range(3):
        result = await read(PublishedFilter(metadata, active))
        current = await index.aactive_sources(kb_id)
        if active == current:
            return result
        active = current
    raise RuntimeError("读取期间来源持续切换版本，请重试")
