import csv
import io

from app.sms_export import COLUMNS, build_export, safe_cell, vendor_ref
from tests.conftest import KEY, OTHER_KEY

URL = "/v1/exports/orchard-sms.csv"


def m(mbr_id, **kw):
    base = {"mbr_id": mbr_id, "first_name": "Ana", "last_name": "Ortega", "phone": "+16155550100",
            "preferred_language": "en", "opted_out": False, "deceased_date": None,
            "last_contact_outcome": None, "gaps": {"GSD": {"status": "open"}}}
    return {**base, **kw}


def test_same_exclusion_rules_as_worklist():
    members = [
        m("SYN-M-000001"),
        m("SYN-M-000002", opted_out=True),
        m("SYN-M-000003", deceased_date="2026-12-01"),
        m("SYN-M-000004", phone=None),
        m("SYN-M-000005", last_contact_outcome="wrong_number"),
        m("SYN-M-000006", gaps={"GSD": {"status": "closed"}}),
        m("SYN-M-000007", gaps={"EED": {"status": "reported_awaiting_claim"}}),
    ]
    rows, manifest = build_export("stonebridge", members)
    assert [r["member_ref"] for r in rows] == [vendor_ref("stonebridge", "SYN-M-000001")]
    assert manifest["excluded_by_reason"] == {"deceased": 1, "no_open_gaps": 2, "no_valid_phone": 1,
                                              "opted_out": 1, "phone_needs_verification": 1}
    assert manifest["rows_included"] + manifest["rows_excluded"] == manifest["members_considered"] == 7


def test_minimum_fields_only():
    rows, _ = build_export("stonebridge", [m("SYN-M-000001", preferred_language="es")])
    assert rows == [{"member_ref": vendor_ref("stonebridge", "SYN-M-000001"), "phone": "+16155550100",
                     "first_name": "Ana", "message_variant": "gap_reminder_es"}]


def test_unsupported_language_falls_back_and_is_counted():
    rows, manifest = build_export("stonebridge", [m("SYN-M-000001", preferred_language="vi")])
    assert rows[0]["message_variant"] == "gap_reminder_en"
    assert manifest["language_fallback_to_en"] == 1


def test_vendor_ref_is_not_mbr_id_and_is_tenant_scoped():
    ref = vendor_ref("stonebridge", "SYN-M-000001")
    assert "SYN-M" not in ref and ref != vendor_ref("acme", "SYN-M-000001")


def test_formula_injection_neutralised():
    assert safe_cell("=HYPERLINK(1)") == "'=HYPERLINK(1)"
    assert safe_cell("Ana") == "Ana"


def test_csv_endpoint_against_real_data(ingested):
    r = ingested.get(URL, headers=KEY)
    assert r.status_code == 200
    assert r.headers["content-type"].startswith("text/csv")
    assert r.headers["cache-control"] == "no-store"
    assert 'filename="stonebridge_sms_20261230.csv"' in r.headers["content-disposition"]
    rows = list(csv.DictReader(io.StringIO(r.text)))
    assert tuple(rows[0].keys()) == COLUMNS
    body = r.text
    assert "SYN-M-" not in body and "GSD" not in body and "EED" not in body and "Ortega" not in body
    manifest = ingested.get("/v1/exports/orchard-sms/manifest", headers=KEY).json()
    assert manifest["rows_included"] == len(rows)
    assert manifest["members_considered"] == 112
    assert all(r["phone"].startswith("+1") for r in rows)
    # members whose GSD gap was closed by a post-snapshot claim and have no other gap are excluded
    closed = ingested.post("/v1/members/lookup", json={"mbr_id": "SYN-M-501595"}, headers=KEY).json()
    assert closed["gaps"] == {"GSD": {"status": "closed", "closed_by_claim_service_date": "2026-12-25"}}
    assert vendor_ref("stonebridge", "SYN-M-501595") not in body


def test_export_needs_auth_and_is_tenant_isolated(ingested):
    assert ingested.get(URL).status_code == 401
    other = ingested.get(URL, headers=OTHER_KEY)
    assert other.status_code == 200 and other.text.strip() == ",".join(COLUMNS)


def test_logged_outcome_opt_out_removes_member_from_next_export(ingested):
    before = ingested.get(URL, headers=KEY).text
    ref = vendor_ref("stonebridge", "SYN-M-046872")
    assert ref in before
    r = ingested.post("/v1/outcomes", headers={**KEY, "Idempotency-Key": "stop-0001-abc"},
                      json={"mbr_id": "SYN-M-046872", "outcome": "do_not_contact", "occurred_at": "2026-12-30T10:00:00Z"})
    assert r.status_code == 201
    assert ref not in ingested.get(URL, headers=KEY).text
