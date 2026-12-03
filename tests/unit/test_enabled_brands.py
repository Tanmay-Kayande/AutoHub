"""Every brand with an adapter is enabled by default, so the monthly pipeline covers it."""

from __future__ import annotations

from autohub.core.settings import Settings
from autohub.ingestion.adapters.registry import available_keys


def test_every_registered_adapter_is_enabled_by_default() -> None:
    enabled = set(Settings(_env_file=None).enabled_brand_keys)  # type: ignore[call-arg]
    assert {"nissan", "volkswagen", "renault", "lexus"} <= enabled
    assert enabled == set(available_keys())
