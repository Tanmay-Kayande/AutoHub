"""Production-mode guards: unsafe development defaults must not survive into production."""

from __future__ import annotations

from typing import Any

import pytest
from pydantic import ValidationError

from autohub.core.settings import Settings

BASE: dict[str, Any] = {
    "database_url": "postgresql://u:p@db/x",
    "secret_key": "k" * 40,
    "environment": "production",
}


def make(**overrides: Any) -> Settings:
    return Settings(_env_file=None, **{**BASE, **overrides})  # type: ignore[call-arg]


def test_production_accepts_an_https_frontend_origin() -> None:
    settings = make(cors_origins="https://autohub.example.com")
    assert settings.is_production
    assert settings.cors_origin_list == ["https://autohub.example.com"]


@pytest.mark.parametrize(
    "origins",
    [
        "",  # nothing set
        "http://localhost:3000,http://127.0.0.1:3000",  # the development default
        "https://autohub.example.com,http://localhost:3000",  # one bad entry is enough
        "*",
        "http://autohub.example.com",  # no TLS
        "https://localhost",
        "https://[::1]",
    ],
)
def test_production_rejects_unsafe_cors_origins(origins: str) -> None:
    with pytest.raises(ValidationError):
        make(cors_origins=origins)


def test_development_keeps_localhost_default() -> None:
    settings = make(environment="development")
    assert not settings.is_production
    assert "http://localhost:3000" in settings.cors_origin_list


def test_production_flag_ignores_case_and_whitespace() -> None:
    assert make(environment=" Production ", cors_origins="https://a.example.com").is_production


def test_short_secret_key_is_rejected() -> None:
    with pytest.raises(ValidationError):
        make(secret_key="short", cors_origins="https://a.example.com")


def test_scheduler_is_off_unless_enabled() -> None:
    assert make(cors_origins="https://a.example.com").scheduler_enabled is False
    assert make(cors_origins="https://a.example.com", scheduler_enabled=True).scheduler_enabled is True
