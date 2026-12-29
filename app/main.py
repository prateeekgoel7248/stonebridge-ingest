import json
import logging
import os
import time
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Literal

from fastapi import Depends, FastAPI, Header, HTTPException, Query, Request
from fastapi.responses import HTMLResponse, JSONResponse, Response
from pydantic import BaseModel, Field, field_validator
from sqlalchemy import text
from sqlalchemy.engine import Engine

from app.config import api_keys, tenant_config
from app.db import make_engine
from app.ingest import chash, ingest_dir, now_iso, rebuild_members
from app.normalize import to_utc_iso
from app.logs import setup_logging
from app.priority import blockers, rank
from app.sms_export import build_export, to_csv

log = logging.getLogger("api")

AGENT_FIELDS = ("member_key", "first_name", "last_name", "preferred_language", "phone", "care_manager",
                "gaps", "last_contact_at", "last_contact_outcome", "opted_out", "deceased_date", "flags")
Outcome = Literal["reached", "no_answer", "voicemail", "wrong_number", "refused", "do_not_contact"]


class OutcomeIn(BaseModel):
    member_key: str | None = None
    mbr_id: str | None = None
    outcome: Outcome
    occurred_at: datetime
    reported_gaps: list[str] = Field(default_factory=list)

    @field_validator("occurred_at")
    @classmethod
    def must_have_offset(cls, v: datetime) -> datetime:
        if v.tzinfo is None:
            raise ValueError("occurred_at needs a timezone offset, e.g. 2026-12-30T10:00:00-06:00")
        return v


class LookupIn(BaseModel):
    mbr_id: str


def create_app(engine: Engine | None = None, clock=lambda: datetime.now(timezone.utc)) -> FastAPI:
    setup_logging()
    app = FastAPI(title="Stonebridge member service", version="1.0.0")
    app.state.engine = engine or make_engine()
    app.state.ready = False
    keys = api_keys()

    data_dir = os.environ.get("DATA_DIR")
    if data_dir and os.environ.get("INGEST_ON_START", "true") == "true":
        for tenant in sorted(set(keys.values())):
            ingest_dir(app.state.engine, tenant, Path(data_dir))
    app.state.ready = True

    @app.middleware("http")
    async def access_log(request: Request, call_next):
        rid = request.headers.get("x-request-id") or uuid.uuid4().hex[:16]
        start = time.perf_counter()
        status = 500
        try:
            response = await call_next(request)
            status = response.status_code
            response.headers["x-request-id"] = rid
            return response
        finally:
            route = request.scope.get("route")
            # Route template only (e.g. /v1/members/{member_key}); never the raw path or query string.
            log.info("request", extra={"fields": {
                "request_id": rid, "method": request.method, "route": getattr(route, "path", "unmatched"),
                "status": status, "duration_ms": round((time.perf_counter() - start) * 1000, 1)}})

    @app.exception_handler(Exception)
    async def unhandled(request: Request, exc: Exception):
        log.error("unhandled_error", exc_info=exc)
        return JSONResponse({"detail": "internal error"}, status_code=500)

    def tenant(x_api_key: str | None = Header(default=None)) -> str:
        t = keys.get(x_api_key or "")
        if not t:
            raise HTTPException(401, "missing or invalid X-API-Key")
        return t

    def load(t: str, where: str, params: dict) -> list[dict]:
        with app.state.engine.connect() as conn:
            rows = conn.execute(text(f"SELECT member_key, data FROM golden_members WHERE tenant_id=:t AND {where}"), {"t": t, **params})
            return [{**json.loads(r.data), "member_key": r.member_key} for r in rows]

    def agent_view(g: dict) -> dict:
        view = {f: g.get(f) for f in AGENT_FIELDS}
        view["contactable"] = not blockers(g) or blockers(g) == ["no_open_gaps"]
        view["blockers"] = blockers(g)
        return view

    def resolve(t: str, member_key: str | None, mbr_id: str | None) -> dict:
        if member_key:
            found = load(t, "member_key=:k", {"k": member_key})
        elif mbr_id:
            found = load(t, "mbr_id=:m", {"m": mbr_id.strip()})
        else:
            raise HTTPException(422, "member_key or mbr_id is required")
        if not found:
            raise HTTPException(404, "member not found")
        return found[0]

    @app.get("/", response_class=HTMLResponse)
    def index():
        return """<!doctype html><html><head><title>Stonebridge member service</title>
<style>body{font-family:system-ui;margin:2rem;max-width:760px;line-height:1.5}code{background:#f2f2f2;padding:1px 4px}</style></head>
<body><h1>Stonebridge member service</h1><p>Synthetic data only. Public pages show aggregates, never member data.</p>
<ul><li><a href="/admin">Admin / ingest status</a> (<a href="/admin/status">JSON</a>)</li>
<li><a href="/healthz">/healthz</a> and <a href="/readyz">/readyz</a></li>
<li><a href="/docs">API docs</a></li></ul>
<p>Member, worklist, outcome and export endpoints need the header <code>X-API-Key</code>; see the repository README.</p>
<ul><li><code>POST /v1/members/lookup</code>, <code>GET /v1/members/{member_key}</code>, <code>GET /v1/members?care_manager=</code></li>
<li><code>GET /v1/worklist?care_manager=</code>, <code>POST /v1/outcomes</code> (Idempotency-Key)</li>
<li><code>GET /v1/exports/orchard-sms.csv</code>, <code>GET /v1/exports/orchard-sms/manifest</code></li></ul>
</body></html>"""

    @app.get("/healthz")
    def healthz():
        return {"status": "ok"}

    @app.get("/readyz")
    def readyz():
        try:
            with app.state.engine.connect() as conn:
                conn.execute(text("SELECT 1"))
        except Exception:
            return JSONResponse({"status": "db_unavailable"}, status_code=503)
        if not app.state.ready:
            return JSONResponse({"status": "starting"}, status_code=503)
        return {"status": "ready"}

    def status_payload() -> dict:
        with app.state.engine.connect() as conn:
            q = lambda sql: [dict(r._mapping) for r in conn.execute(text(sql))]
            counts = {name: {r["tenant_id"]: r["n"] for r in q(f"SELECT tenant_id, COUNT(*) AS n FROM {name} GROUP BY tenant_id")}
                      for name in ("golden_members", "member_source", "claims", "outcomes", "dead_letters", "raw_records")}
            runs = q("""SELECT tenant_id, source, file_name, started_at, finished_at, rows_seen, rows_applied,
                        rows_rejected, status FROM ingest_runs ORDER BY id DESC LIMIT 15""")
            flags: dict[str, int] = {}
            gap_status: dict[str, int] = {}
            for r in conn.execute(text("SELECT data FROM golden_members")):
                g = json.loads(r.data)
                for f in g["flags"]:
                    flags[f] = flags.get(f, 0) + 1
                for m, v in g["gaps"].items():
                    gap_status[f"{m}:{v['status']}"] = gap_status.get(f"{m}:{v['status']}", 0) + 1
        return {"counts": counts, "data_quality_flags": dict(sorted(flags.items())),
                "gap_status": dict(sorted(gap_status.items())),
                "last_ingest": runs[0] if runs else None, "recent_ingest_runs": runs}

    @app.get("/admin/status")
    def admin_status():
        return status_payload()

    @app.get("/admin", response_class=HTMLResponse)
    def admin_view():
        s = status_payload()
        rows = "".join(
            f"<tr><td>{r['finished_at']}</td><td>{r['tenant_id']}</td><td>{r['file_name']}</td><td>{r['rows_seen']}</td>"
            f"<td>{r['rows_applied']}</td><td>{r['rows_rejected']}</td><td>{r['status']}</td></tr>" for r in s["recent_ingest_runs"])
        pre = lambda d: f"<pre>{json.dumps(d, indent=2)}</pre>"
        return f"""<!doctype html><html><head><title>Stonebridge ingest status</title>
<style>body{{font-family:system-ui;margin:2rem;max-width:960px}}td,th{{padding:4px 10px;border-bottom:1px solid #ddd;text-align:left}}</style></head>
<body><h1>Ingest status</h1><p>Aggregates only; no member data on this page.</p>
<h2>Counts</h2>{pre(s['counts'])}<h2>Gap status</h2>{pre(s['gap_status'])}
<h2>Data-quality flags</h2>{pre(s['data_quality_flags'])}
<h2>Recent ingest runs</h2><table><tr><th>finished</th><th>tenant</th><th>file</th><th>seen</th><th>applied</th><th>rejected</th><th>status</th></tr>{rows}</table>
</body></html>"""

    @app.post("/v1/members/lookup")
    def lookup(body: LookupIn, t: str = Depends(tenant)):
        # POST so the member id travels in the body, never in a URL or access log.
        return agent_view(resolve(t, None, body.mbr_id))

    @app.get("/v1/members/{member_key}")
    def get_member(member_key: str, t: str = Depends(tenant)):
        return agent_view(resolve(t, member_key, None))

    @app.get("/v1/members")
    def list_members(care_manager: str = Query(..., min_length=1), limit: int = Query(50, ge=1, le=500),
                     offset: int = Query(0, ge=0), t: str = Depends(tenant)):
        members = sorted(load(t, "care_manager=:cm", {"cm": care_manager}), key=lambda g: g["mbr_id"])
        return {"care_manager": care_manager, "total": len(members),
                "items": [agent_view(g) for g in members[offset:offset + limit]]}

    @app.get("/v1/worklist")
    def worklist(care_manager: str = Query(..., min_length=1), limit: int = Query(50, ge=1, le=500), t: str = Depends(tenant)):
        ranked, blocked = rank(load(t, "care_manager=:cm", {"cm": care_manager}), clock())
        items = [{**agent_view(g), "priority": g["priority"], "priority_reasons": g["priority_reasons"]} for g in ranked[:limit]]
        return {"care_manager": care_manager, "as_of": clock().strftime("%Y-%m-%dT%H:%M:%SZ"),
                "total_callable": len(ranked), "excluded_by_reason": blocked, "items": items}

    @app.post("/v1/outcomes", status_code=201)
    def post_outcome(body: OutcomeIn, idempotency_key: str = Header(..., alias="Idempotency-Key", min_length=8, max_length=128),
                     t: str = Depends(tenant)):
        cfg = tenant_config(t)
        if body.occurred_at.astimezone(timezone.utc) > clock() + timedelta(minutes=5):
            raise HTTPException(422, "occurred_at is in the future")
        unknown = set(body.reported_gaps) - cfg.measures
        if unknown:
            raise HTTPException(422, f"unknown measures: {sorted(unknown)}")
        g = resolve(t, body.member_key, body.mbr_id)
        occurred = to_utc_iso(body.occurred_at)
        req_hash = chash({"m": g["mbr_id"], "o": body.outcome, "at": occurred, "gaps": sorted(body.reported_gaps)})
        with app.state.engine.begin() as conn:
            res = conn.execute(text("""INSERT INTO outcomes VALUES (:t, :k, :m, :o, :at, :gaps, :rec, :h)
                ON CONFLICT DO NOTHING"""), {"t": t, "k": idempotency_key, "m": g["mbr_id"], "o": body.outcome,
                                              "at": occurred, "gaps": json.dumps(sorted(body.reported_gaps)),
                                              "rec": now_iso(), "h": req_hash})
            if not res.rowcount:
                existing = conn.execute(text("SELECT request_hash FROM outcomes WHERE tenant_id=:t AND idempotency_key=:k"),
                                        {"t": t, "k": idempotency_key}).scalar()
                if existing != req_hash:
                    raise HTTPException(409, "Idempotency-Key reused with a different request")
                replay = True
            else:
                replay = False
                conn.execute(text("INSERT INTO audit_log (tenant_id, mbr_id, event, detail, at) VALUES (:t, :m, 'outcome_logged', :d, :at)"),
                             {"t": t, "m": g["mbr_id"], "d": json.dumps({"outcome": body.outcome, "occurred_at": occurred}), "at": now_iso()})
                rebuild_members(conn, cfg, {g["mbr_id"]})
        member = agent_view(resolve(t, g["member_key"], None))
        return JSONResponse({"replayed": replay, "member": member}, status_code=200 if replay else 201)

    def sms_export(t: str):
        rows, manifest = build_export(t, load(t, "1=1", {}))
        manifest["generated_at"] = clock().strftime("%Y-%m-%dT%H:%M:%SZ")
        return rows, manifest

    @app.get("/v1/exports/orchard-sms.csv")
    def orchard_sms_csv(t: str = Depends(tenant)):
        rows, manifest = sms_export(t)
        log.info("sms_export", extra={"fields": {"tenant": t, "rows_included": manifest["rows_included"],
                                                 "rows_excluded": manifest["rows_excluded"]}})
        filename = f"{t}_sms_{clock().strftime('%Y%m%d')}.csv"
        return Response(to_csv(rows), media_type="text/csv; charset=utf-8", headers={
            "Content-Disposition": f'attachment; filename="{filename}"', "Cache-Control": "no-store"})

    @app.get("/v1/exports/orchard-sms/manifest")
    def orchard_sms_manifest(t: str = Depends(tenant)):
        return sms_export(t)[1]

    return app
