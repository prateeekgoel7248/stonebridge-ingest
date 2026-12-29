import os
from datetime import datetime, timezone
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, text

from app.db import make_engine
from app.main import create_app

DATA = Path(__file__).resolve().parent.parent / "data"
NOW = datetime(2026, 12, 30, 12, 0, tzinfo=timezone.utc)
KEY = {"X-API-Key": "sb-test"}
OTHER_KEY = {"X-API-Key": "acme-test"}


@pytest.fixture
def db_url(tmp_path):
    pg = os.environ.get("PG_TEST_URL")
    if not pg:
        return f"sqlite:///{tmp_path / 'test.db'}"
    engine = create_engine(pg)
    with engine.begin() as conn:
        conn.execute(text("DROP SCHEMA public CASCADE; CREATE SCHEMA public"))
    engine.dispose()
    return pg


@pytest.fixture
def make_client(db_url, monkeypatch):
    monkeypatch.setenv("API_KEYS", "stonebridge:sb-test,acme:acme-test")
    monkeypatch.delenv("DATA_DIR", raising=False)

    def _make():
        return TestClient(create_app(make_engine(db_url), clock=lambda: NOW))
    return _make


@pytest.fixture
def ingested(make_client, db_url):
    from app.ingest import ingest_dir
    ingest_dir(make_engine(db_url), "stonebridge", DATA)
    return make_client()
