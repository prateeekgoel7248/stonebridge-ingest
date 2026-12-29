import argparse
import hashlib
import hmac
import json
import logging
from datetime import datetime, timezone
from pathlib import Path

from sqlalchemy import text
from sqlalchemy.engine import Connection, Engine

from app.config import TenantConfig, member_key_secret, tenant_config
from app.merge import build_golden
from app.normalize import RejectRecord, normalize_claim, normalize_member

log = logging.getLogger("ingest")
MEMBER_SOURCE = "members_api"
SOURCE_RANK = {"members_api": 10}


def now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def chash(obj) -> str:
    return hashlib.sha256(json.dumps(obj, sort_keys=True, separators=(",", ":")).encode()).hexdigest()


def member_key(tenant_id: str, mbr_id: str) -> str:
    """Opaque, stable id for URLs and bookmarks; mbr_id itself never appears in a URL."""
    return hmac.new(member_key_secret(), f"{tenant_id}:{mbr_id}".encode(), hashlib.sha256).hexdigest()[:24]


def _dead_letter(conn: Connection, tenant: str, source: str, row: dict, reason: str) -> None:
    conn.execute(text("""INSERT INTO dead_letters VALUES (:t, :s, :h, :r, :p, :at)
        ON CONFLICT DO NOTHING"""), {"t": tenant, "s": source, "h": chash(row), "r": reason,
                                     "p": json.dumps(row), "at": now_iso()})


def _raw(conn: Connection, tenant: str, source: str, key: str, event_time: str, row: dict) -> None:
    conn.execute(text("""INSERT INTO raw_records VALUES (:t, :s, :k, :h, :e, :p, :at)
        ON CONFLICT DO NOTHING"""), {"t": tenant, "s": source, "k": key, "h": chash(row), "e": event_time,
                                     "p": json.dumps(row), "at": now_iso()})


def ingest_members_page(conn: Connection, cfg: TenantConfig, page: dict) -> tuple[int, int, int, set[str]]:
    snapshot = page["snapshot_date"]
    event_time = f"{snapshot}T00:00:00Z"
    seen = applied = rejected = 0
    touched: set[str] = set()
    for row in page.get("data", []):
        seen += 1
        try:
            norm = normalize_member(row, snapshot, cfg)
        except (RejectRecord, ValueError, TypeError) as e:
            rejected += 1
            _dead_letter(conn, cfg.tenant_id, MEMBER_SOURCE, row, str(e))
            continue
        _raw(conn, cfg.tenant_id, MEMBER_SOURCE, norm["mbr_id"], event_time, row)
        h = chash(norm)
        # Applies only if strictly newer by (event_time, content_hash): replays are no-ops and an
        # older snapshot arriving late can never roll a record back.
        res = conn.execute(text("""
            INSERT INTO member_source VALUES (:t, :m, :s, :rank, :e, :h, :d)
            ON CONFLICT (tenant_id, mbr_id, source) DO UPDATE SET
                event_time = excluded.event_time, content_hash = excluded.content_hash, data = excluded.data
            WHERE (excluded.event_time, excluded.content_hash) > (member_source.event_time, member_source.content_hash)
        """), {"t": cfg.tenant_id, "m": norm["mbr_id"], "s": MEMBER_SOURCE, "rank": SOURCE_RANK[MEMBER_SOURCE],
               "e": event_time, "h": h, "d": json.dumps(norm)})
        if res.rowcount:
            applied += 1
            touched.add(norm["mbr_id"])
    return seen, applied, rejected, touched


def ingest_claims(conn: Connection, cfg: TenantConfig, payload: dict) -> tuple[int, int, int, set[str]]:
    seen = applied = rejected = 0
    touched: set[str] = set()
    for row in payload.get("data", []):
        seen += 1
        try:
            c = normalize_claim(row)
        except RejectRecord as e:
            rejected += 1
            _dead_letter(conn, cfg.tenant_id, "claims", row, str(e))
            continue
        # The feed has no claim_id; (member, code, service date) is the natural key. A later
        # resend of the same key (e.g. a reversal) replaces it only if received later.
        key = f"{c['mbr_id']}|{c['code']}|{c['service_date']}"
        _raw(conn, cfg.tenant_id, "claims", key, c["received_date"], row)
        h = chash(c)
        res = conn.execute(text("""
            INSERT INTO claims VALUES (:t, :k, :m, :code, :sd, :rd, :note, :h)
            ON CONFLICT (tenant_id, claim_key) DO UPDATE SET
                received_date = excluded.received_date, note = excluded.note, content_hash = excluded.content_hash
            WHERE (excluded.received_date, excluded.content_hash) > (claims.received_date, claims.content_hash)
        """), {"t": cfg.tenant_id, "k": key, "m": c["mbr_id"], "code": c["code"], "sd": c["service_date"],
               "rd": c["received_date"], "note": c["note"], "h": h})
        if res.rowcount:
            applied += 1
            touched.add(c["mbr_id"])
    return seen, applied, rejected, touched


def rebuild_members(conn: Connection, cfg: TenantConfig, mbr_ids: set[str]) -> int:
    rebuilt = 0
    for mbr_id in sorted(mbr_ids):
        p = {"t": cfg.tenant_id, "m": mbr_id}
        sources = [{"source": r.source, "rank": r.rank, "event_time": r.event_time, "data": json.loads(r.data)}
                   for r in conn.execute(text("SELECT source, rank, event_time, data FROM member_source WHERE tenant_id=:t AND mbr_id=:m"), p)]
        if not sources:
            continue  # claims/outcomes for a member we have no roster row for yet; rebuilt when it arrives
        claims = [dict(r._mapping) for r in conn.execute(text(
            "SELECT code, service_date, received_date, note FROM claims WHERE tenant_id=:t AND mbr_id=:m"), p)]
        outcomes = [{"outcome": r.outcome, "occurred_at": r.occurred_at, "reported_gaps": json.loads(r.reported_gaps)}
                    for r in conn.execute(text("SELECT outcome, occurred_at, reported_gaps FROM outcomes WHERE tenant_id=:t AND mbr_id=:m"), p)]
        g = build_golden(sources, claims, outcomes, cfg)
        g["mbr_id"] = mbr_id
        new = json.dumps(g, sort_keys=True)
        old = conn.execute(text("SELECT data FROM golden_members WHERE tenant_id=:t AND mbr_id=:m"), p).scalar()
        if old == new:
            continue
        conn.execute(text("""
            INSERT INTO golden_members VALUES (:t, :m, :k, :cm, :d, :at)
            ON CONFLICT (tenant_id, mbr_id) DO UPDATE SET
                care_manager = excluded.care_manager, data = excluded.data, updated_at = excluded.updated_at
        """), {**p, "k": member_key(cfg.tenant_id, mbr_id), "cm": g.get("care_manager"), "d": new, "at": now_iso()})
        conn.execute(text("INSERT INTO audit_log (tenant_id, mbr_id, event, detail, at) VALUES (:t, :m, 'golden_rebuilt', :d, :at)"),
                     {**p, "d": json.dumps({"gaps": g["gaps"], "flags": g["flags"]}), "at": now_iso()})
        rebuilt += 1
    return rebuilt


def ingest_file(engine: Engine, tenant_id: str, path: Path) -> dict:
    cfg = tenant_config(tenant_id)
    raw_bytes = path.read_bytes()
    payload = json.loads(raw_bytes)
    source = "claims" if "claims" in path.name else MEMBER_SOURCE if "members" in path.name else None
    if source is None:
        return {"file": path.name, "skipped": "not an ingestible export"}
    started = now_iso()
    with engine.begin() as conn:
        if source == "claims":
            seen, applied, rejected, touched = ingest_claims(conn, cfg, payload)
        else:
            seen, applied, rejected, touched = ingest_members_page(conn, cfg, payload)
        rebuilt = rebuild_members(conn, cfg, touched)
        conn.execute(text("""INSERT INTO ingest_runs (tenant_id, source, file_name, content_hash, started_at,
            finished_at, rows_seen, rows_applied, rows_rejected, status)
            VALUES (:t, :s, :f, :h, :st, :fin, :seen, :ap, :rej, 'ok')"""),
                     {"t": tenant_id, "s": source, "f": path.name, "h": hashlib.sha256(raw_bytes).hexdigest(),
                      "st": started, "fin": now_iso(), "seen": seen, "ap": applied, "rej": rejected})
    result = {"file": path.name, "source": source, "rows_seen": seen, "rows_applied": applied,
              "rows_rejected": rejected, "members_rebuilt": rebuilt}
    log.info("ingest_file", extra={"fields": {"tenant": tenant_id, **result}})
    return result


def ingest_dir(engine: Engine, tenant_id: str, data_dir: Path) -> list[dict]:
    # Members first so claims find their roster rows; order is not required for correctness.
    files = sorted(data_dir.glob("members_page_*.json")) + sorted(data_dir.glob("*claims*.json"))
    return [ingest_file(engine, tenant_id, f) for f in files]


def main() -> None:
    from app.db import make_engine
    from app.logs import setup_logging

    setup_logging()
    parser = argparse.ArgumentParser(description="Ingest export files for a tenant")
    parser.add_argument("data_dir", type=Path)
    parser.add_argument("--tenant", default="stonebridge")
    args = parser.parse_args()
    for r in ingest_dir(make_engine(), args.tenant, args.data_dir):
        print(json.dumps(r))


if __name__ == "__main__":
    main()
