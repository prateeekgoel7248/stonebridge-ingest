from sqlalchemy import create_engine, text
from sqlalchemy.engine import Engine

from app.config import database_url

# Portable across SQLite (local/tests) and Postgres (deployed). Times are UTC ISO strings,
# so lexical order == chronological order.
SCHEMA = [
    """CREATE TABLE IF NOT EXISTS ingest_runs (
        id INTEGER PRIMARY KEY {autoinc}, tenant_id TEXT NOT NULL, source TEXT NOT NULL,
        file_name TEXT NOT NULL, content_hash TEXT NOT NULL, started_at TEXT NOT NULL,
        finished_at TEXT, rows_seen INTEGER DEFAULT 0, rows_applied INTEGER DEFAULT 0,
        rows_rejected INTEGER DEFAULT 0, status TEXT NOT NULL)""",
    """CREATE TABLE IF NOT EXISTS raw_records (
        tenant_id TEXT NOT NULL, source TEXT NOT NULL, record_key TEXT NOT NULL,
        content_hash TEXT NOT NULL, event_time TEXT NOT NULL, payload TEXT NOT NULL,
        first_seen_at TEXT NOT NULL,
        PRIMARY KEY (tenant_id, source, record_key, content_hash))""",
    """CREATE TABLE IF NOT EXISTS member_source (
        tenant_id TEXT NOT NULL, mbr_id TEXT NOT NULL, source TEXT NOT NULL, rank INTEGER NOT NULL,
        event_time TEXT NOT NULL, content_hash TEXT NOT NULL, data TEXT NOT NULL,
        PRIMARY KEY (tenant_id, mbr_id, source))""",
    """CREATE TABLE IF NOT EXISTS claims (
        tenant_id TEXT NOT NULL, claim_key TEXT NOT NULL, mbr_id TEXT NOT NULL, code TEXT NOT NULL,
        service_date TEXT NOT NULL, received_date TEXT NOT NULL, note TEXT NOT NULL,
        content_hash TEXT NOT NULL,
        PRIMARY KEY (tenant_id, claim_key))""",
    "CREATE INDEX IF NOT EXISTS claims_member ON claims (tenant_id, mbr_id)",
    """CREATE TABLE IF NOT EXISTS outcomes (
        tenant_id TEXT NOT NULL, idempotency_key TEXT NOT NULL, mbr_id TEXT NOT NULL,
        outcome TEXT NOT NULL, occurred_at TEXT NOT NULL, reported_gaps TEXT NOT NULL,
        recorded_at TEXT NOT NULL, request_hash TEXT NOT NULL,
        PRIMARY KEY (tenant_id, idempotency_key))""",
    "CREATE INDEX IF NOT EXISTS outcomes_member ON outcomes (tenant_id, mbr_id)",
    """CREATE TABLE IF NOT EXISTS golden_members (
        tenant_id TEXT NOT NULL, mbr_id TEXT NOT NULL, member_key TEXT NOT NULL,
        care_manager TEXT, data TEXT NOT NULL, updated_at TEXT NOT NULL,
        PRIMARY KEY (tenant_id, mbr_id))""",
    "CREATE UNIQUE INDEX IF NOT EXISTS golden_key ON golden_members (tenant_id, member_key)",
    "CREATE INDEX IF NOT EXISTS golden_cm ON golden_members (tenant_id, care_manager)",
    """CREATE TABLE IF NOT EXISTS dead_letters (
        tenant_id TEXT NOT NULL, source TEXT NOT NULL, content_hash TEXT NOT NULL,
        reason TEXT NOT NULL, payload TEXT NOT NULL, first_seen_at TEXT NOT NULL,
        PRIMARY KEY (tenant_id, source, content_hash))""",
    """CREATE TABLE IF NOT EXISTS audit_log (
        id INTEGER PRIMARY KEY {autoinc}, tenant_id TEXT NOT NULL, mbr_id TEXT NOT NULL,
        event TEXT NOT NULL, detail TEXT NOT NULL, at TEXT NOT NULL)""",
]


def make_engine(url: str | None = None) -> Engine:
    url = url or database_url()
    kwargs = {"connect_args": {"check_same_thread": False}} if url.startswith("sqlite") else {"pool_pre_ping": True}
    engine = create_engine(url, **kwargs)
    is_pg = engine.dialect.name == "postgresql"
    with engine.begin() as conn:
        for stmt in SCHEMA:
            stmt = stmt.replace("INTEGER PRIMARY KEY {autoinc}", "BIGSERIAL PRIMARY KEY" if is_pg else "INTEGER PRIMARY KEY AUTOINCREMENT")
            conn.execute(text(stmt))
    return engine
