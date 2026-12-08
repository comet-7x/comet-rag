from __future__ import annotations

import pytest


def test_ingest_metadata_budget_applies_to_api_and_service():
    from comet_rag.api.schemas.ingest import IngestSubmit  # noqa: PLC0415
    from comet_rag.services.ingestion import IngestRequest  # noqa: PLC0415

    for model in (IngestSubmit, IngestRequest):
        assert model(kb_id="kb", source="source", metadata={"key": "ok"}).metadata == {
            "key": "ok"
        }
        for metadata in (
            {"large": "x" * 65536},
            {"nonfinite": float("nan")},
            {"invalid": object()},
        ):
            with pytest.raises(ValueError):
                model(kb_id="kb", source="source", metadata=metadata)
