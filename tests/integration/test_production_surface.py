"""/ready and the production-only surface (no interactive docs)."""

from __future__ import annotations

from collections.abc import Iterator
from typing import Any

import pytest
from fastapi.testclient import TestClient

from autohub.core.settings import get_settings


def test_ready_reports_current_schema(client: Any) -> None:
    response = client.get("/ready")
    assert response.status_code == 200
    body = response.json()
    assert body["status"] == "ok" and body["database"] == "ok" and body["migrations"] == "ok"


def test_ready_is_503_when_schema_is_behind(client: Any, db: Any) -> None:
    from sqlalchemy import text

    db.execute(text("UPDATE alembic_version SET version_num = '000000000000'"))
    response = client.get("/ready")
    assert response.status_code == 503
    assert response.json()["migrations"] == "outdated"
    # liveness is independent of the schema revision
    assert client.get("/health").status_code == 200


@pytest.fixture()
def production_client(monkeypatch: pytest.MonkeyPatch) -> Iterator[TestClient]:
    from autohub.main import create_app

    settings = get_settings()
    monkeypatch.setattr(settings, "environment", "production")
    with TestClient(create_app(), raise_server_exceptions=False) as test_client:
        yield test_client


def test_production_does_not_publish_interactive_docs(production_client: TestClient) -> None:
    for path in ("/docs", "/redoc", "/openapi.json"):
        assert production_client.get(path).status_code == 404
    assert "docs" not in production_client.get("/").json()


def test_development_publishes_docs(client: Any) -> None:
    assert client.get("/docs").status_code == 200
    assert client.get("/").json()["docs"] == "/docs"
