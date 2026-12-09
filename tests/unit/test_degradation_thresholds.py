from __future__ import annotations

import pytest

from comet_rag.config.schemas import LimitsConfig


@pytest.mark.parametrize(
    "name,value",
    [
        ("degrade_failure_rate", (-0.2, 0.5, 0.8)),
        ("degrade_failure_rate", (0, 0.5, 0.8)),
        ("degrade_failure_rate", (0.2, 0.5, 1.1)),
        ("degrade_failure_rate", (float("nan"), 0.5, 0.8)),
        ("degrade_saturation", (2, -5, 10)),
        ("degrade_saturation", (2, 5, float("inf"))),
        ("degrade_saturation", (10, 5, 2)),
    ],
)
def test_degradation_thresholds_fail_config_preflight(name, value):
    with pytest.raises(ValueError):
        LimitsConfig(**{name: value})
