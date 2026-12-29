import json
import logging
import shutil

from sqlalchemy import text

from app.db import make_engine
from app.ingest import ingest_dir
from tests.conftest import DATA, KEY, OTHER_KEY


def snapshot(db_url):
    with make_engine(db_url).connect() as conn:
        return {t: conn.execute(text(f"SELECT * FROM {t} ORDER BY 1, 2")).fetchall()
                for t in ("golden_members", "member_source", "claims", "raw_records", "dead_letters")}


def test_reingest_changes_nothing(ingested, db_url):
    before = snapshot(db_url)
    results = ingest_dir(make_engine(db_url), "stonebridge", DATA)
    assert all(r["rows_applied"] == 0 and r["members_rebuilt"] == 0 for r in results)
    assert snapshot(db_url) == before
    assert len(before["golden_members"]) == 112


def test_older_snapshot_never_rolls_back(ingested, db_url, tmp_path):
    page = json.loads((DATA / "members_page_1.json").read_text())
    page["snapshot_date"] = "2026-12-01"
    page["data"][0]["care_manager"] = "Stale X."
    (tmp_path / "members_page_1.json").write_text(json.dumps(page))
    ingest_dir(make_engine(db_url), "stonebridge", tmp_path)
    r = ingested.post("/v1/members/lookup", json={"mbr_id": page["data"][0]["mbr_id"]}, headers=KEY)
    assert r.json()["care_manager"] == "Ito M."


def test_newer_snapshot_applies(ingested, db_url, tmp_path):
    page = json.loads((DATA / "members_page_1.json").read_text())
    page["snapshot_date"] = "2026-12-29"
    page["data"][0]["care_manager"] = "Gomez L."
    (tmp_path / "members_page_1.json").write_text(json.dumps(page))
    ingest_dir(make_engine(db_url), "stonebridge", tmp_path)
    r = ingested.post("/v1/members/lookup", json={"mbr_id": page["data"][0]["mbr_id"]}, headers=KEY)
    assert r.json()["care_manager"] == "Gomez L."


def test_claims_ingested_before_members_still_close_gap(make_client, db_url, tmp_path):
    shutil.copy(DATA / "recent_claims.json", tmp_path)
    ingest_dir(make_engine(db_url), "stonebridge", tmp_path)
    ingest_dir(make_engine(db_url), "stonebridge", DATA)
    r = make_client().post("/v1/members/lookup", json={"mbr_id": "SYN-M-501595"}, headers=KEY)
    assert r.json()["gaps"]["GSD"]["status"] == "closed"


def test_real_data_defects_handled(ingested):
    get = lambda mid: ingested.post("/v1/members/lookup", json={"mbr_id": mid}, headers=KEY).json()
    assert get("SYN-M-501595")["gaps"]["GSD"]["status"] == "closed"        # closing claim after snapshot
    assert get("SYN-M-571455")["gaps"]["GSD"]["status"] == "open"          # A1C-LAB informational only
    assert get("SYN-M-359798")["phone"] is None                            # 7-digit phone
    assert get("SYN-M-358765")["last_contact_at"] is None                  # future-dated contact dropped
    assert get("SYN-M-747765")["opted_out"] is True                        # opt-out "1"


def test_tenant_isolation_and_auth(ingested):
    assert ingested.post("/v1/members/lookup", json={"mbr_id": "SYN-M-501595"}, headers=OTHER_KEY).status_code == 404
    assert ingested.get("/v1/worklist", params={"care_manager": "Ito M."}, headers=OTHER_KEY).json()["total_callable"] == 0
    assert ingested.get("/v1/worklist", params={"care_manager": "Ito M."}).status_code == 401


def test_worklist_excludes_blocked_and_is_sorted(ingested):
    body = ingested.get("/v1/worklist", params={"care_manager": "Ito M."}, headers=KEY).json()
    prios = [i["priority"] for i in body["items"]]
    assert prios == sorted(prios, reverse=True)
    assert all(not i["opted_out"] and i["phone"] for i in body["items"])
    assert body["total_callable"] + 0 < 20 and body["excluded_by_reason"]


def test_list_by_care_manager(ingested):
    body = ingested.get("/v1/members", params={"care_manager": "Engström K."}, headers=KEY).json()
    assert body["total"] == 18


def test_outcome_persists_across_restart_and_is_idempotent(ingested, make_client):
    target = ingested.post("/v1/members/lookup", json={"mbr_id": "SYN-M-046872"}, headers=KEY).json()
    body = {"member_key": target["member_key"], "outcome": "reached", "occurred_at": "2026-12-30T05:00:00-06:00",
            "reported_gaps": ["EED"]}
    h = {**KEY, "Idempotency-Key": "call-0001-abc"}
    first = ingested.post("/v1/outcomes", json=body, headers=h)
    assert first.status_code == 201
    assert first.json()["member"]["gaps"]["EED"]["status"] == "reported_awaiting_claim"
    assert first.json()["member"]["last_contact_at"] == "2026-12-30T11:00:00Z"
    again = ingested.post("/v1/outcomes", json=body, headers=h)
    assert again.status_code == 200 and again.json()["replayed"] is True
    assert ingested.post("/v1/outcomes", json={**body, "outcome": "voicemail"}, headers=h).status_code == 409

    restarted = make_client()
    m = restarted.get(f"/v1/members/{target['member_key']}", headers=KEY).json()
    assert m["gaps"]["EED"]["status"] == "reported_awaiting_claim"
    assert restarted.get("/admin/status").json()["counts"]["outcomes"] == {"stonebridge": 1}


def test_outcome_validation(ingested):
    h = {**KEY, "Idempotency-Key": "call-0002-abc"}
    base = {"mbr_id": "SYN-M-046872", "outcome": "reached"}
    assert ingested.post("/v1/outcomes", json={**base, "occurred_at": "2026-12-30T09:00:00"}, headers=h).status_code == 422
    assert ingested.post("/v1/outcomes", json={**base, "occurred_at": "2027-02-01T09:00:00Z"}, headers=h).status_code == 422
    assert ingested.post("/v1/outcomes", json={**base, "occurred_at": "2026-12-30T09:00:00Z", "reported_gaps": ["XYZ"]}, headers=h).status_code == 422


def test_no_member_data_in_logs(ingested, caplog):
    caplog.set_level(logging.INFO)
    r = ingested.post("/v1/members/lookup", json={"mbr_id": "SYN-M-046872"}, headers=KEY)
    ingested.get(f"/v1/members/{r.json()['member_key']}", headers=KEY)
    logged = " ".join(json.dumps(getattr(rec, "fields", {})) + rec.getMessage() for rec in caplog.records if rec.name in ("api", "ingest"))
    assert "SYN-M-046872" not in logged and "Irene" not in logged and r.json()["member_key"] not in logged
    assert "/v1/members/{member_key}" in logged


def test_health_ready_admin(ingested):
    assert ingested.get("/healthz").json() == {"status": "ok"}
    assert ingested.get("/").status_code == 200 and "/admin" in ingested.get("/").text
    assert ingested.get("/readyz").json() == {"status": "ready"}
    status = ingested.get("/admin/status").json()
    assert status["counts"]["golden_members"] == {"stonebridge": 112}
    html = ingested.get("/admin").text
    assert "Ingest status" in html and "SYN-M-" not in html
