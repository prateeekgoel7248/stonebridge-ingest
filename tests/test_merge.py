import pytest

from app.config import tenant_config
from app.merge import build_golden
from app.normalize import RejectRecord, normalize_member, normalize_phone, parse_opt_out

CFG = tenant_config("stonebridge")


def row(**kw):
    base = {"mbr_id": "SYN-M-000001", "first_name": "A", "last_name": "B", "phone": "(615) 555-0174",
            "care_manager": "Ito M.", "risk_score": 2.0, "open_gaps": ["GSD", "EED"],
            "last_contact_at": "2026-12-09T15:32:00Z", "last_contact_outcome": "no_answer",
            "outreach_opt_out": "N", "deceased_date": None}
    return {**base, **kw}


def src(data, event_time="2026-12-22T00:00:00Z", rank=10):
    return {"source": "members_api", "rank": rank, "event_time": event_time, "data": data}


@pytest.mark.parametrize("raw,expected", [
    ("(615) 555-0174", ("+16155550174", None)),
    ("5550100", (None, "phone_invalid")),
    ("(615) 555-01", (None, "phone_invalid")),
    ("000-000-0000", (None, "phone_invalid")),
    ("", (None, "phone_missing")),
    ("N/A", (None, "phone_missing")),
])
def test_phone_normalisation(raw, expected):
    assert normalize_phone(raw) == expected


@pytest.mark.parametrize("raw,expected", [
    ("Y", (True, None)), ("TRUE", (True, None)), ("1", (True, None)), ("yes", (True, None)),
    ("N", (False, None)), ("no", (False, None)), ("0", (False, None)),
    ("", (False, "opt_out_blank")), ("maybe", (True, "opt_out_unrecognised")),
])
def test_opt_out_values(raw, expected):
    assert parse_opt_out(raw) == expected


def test_mixed_offsets_normalised_to_utc():
    m = normalize_member(row(last_contact_at="2026-11-05T11:39:00-05:00"), "2026-12-22", CFG)
    assert m["last_contact_at"] == "2026-11-05T16:39:00Z"


def test_naive_timestamp_uses_tenant_zone_and_is_flagged():
    m = normalize_member(row(last_contact_at="2026-11-05T11:39:00"), "2026-12-22", CFG)
    assert m["last_contact_at"] == "2026-11-05T17:39:00Z"  # America/Chicago is UTC-6 in November
    assert "tz_assumed" in m["flags"]


def test_contact_after_snapshot_is_dropped():
    m = normalize_member(row(last_contact_at="2026-12-31T06:00:00Z"), "2026-12-22", CFG)
    assert m["last_contact_at"] is None
    assert "last_contact_after_snapshot" in m["flags"]


def test_bad_mbr_id_rejected():
    with pytest.raises(RejectRecord):
        normalize_member(row(mbr_id=""), "2026-12-22", CFG)


def claim(code="GSD", note="closes_gap", service="2026-12-25", received="2026-12-27"):
    return {"code": code, "note": note, "service_date": service, "received_date": received}


def golden(claims=(), outcomes=(), **kw):
    return build_golden([src(normalize_member(row(**kw), "2026-12-22", CFG))], list(claims), list(outcomes), CFG)


def test_qualifying_claim_closes_gap_after_snapshot():
    g = golden([claim()])
    assert g["gaps"]["GSD"] == {"status": "closed", "closed_by_claim_service_date": "2026-12-25"}
    assert g["gaps"]["EED"]["status"] == "open"


def test_informational_claim_does_not_close():
    assert golden([claim(code="A1C-LAB", note="informational")])["gaps"]["GSD"]["status"] == "open"


def test_reversal_does_not_close_and_out_of_window_ignored():
    assert golden([claim(note="reversal")])["gaps"]["GSD"]["status"] == "open"
    assert golden([claim(service="2025-12-30")])["gaps"]["GSD"]["status"] == "open"


def test_reported_outcome_is_pending_not_closed():
    g = golden(outcomes=[{"outcome": "reached", "occurred_at": "2026-12-29T15:00:00Z", "reported_gaps": ["EED"]}])
    assert g["gaps"]["EED"]["status"] == "reported_awaiting_claim"
    assert g["last_contact_at"] == "2026-12-29T15:00:00Z"
    assert g["last_contact_outcome"] == "reached"


def test_older_outcome_does_not_replace_newer_export_contact():
    g = golden(outcomes=[{"outcome": "voicemail", "occurred_at": "2026-10-01T15:00:00Z", "reported_gaps": []}])
    assert g["last_contact_outcome"] == "no_answer"


def test_latest_event_time_wins_per_field_and_null_never_overwrites():
    old = src(normalize_member(row(care_manager="Old C.", phone="(615) 555-0111"), "2026-12-01", CFG), "2026-12-01T00:00:00Z")
    new = src(normalize_member(row(care_manager="New C.", phone=""), "2026-12-22", CFG), "2026-12-22T00:00:00Z")
    g = build_golden([new, old], [], [], CFG)
    assert g["care_manager"] == "New C."
    assert g["phone"] == "+16155550111"
    # same result regardless of input order
    assert build_golden([old, new], [], [], CFG) == g


def test_do_not_contact_outcome_opts_member_out():
    g = golden(outcomes=[{"outcome": "do_not_contact", "occurred_at": "2026-12-29T15:00:00Z", "reported_gaps": []}])
    assert g["opted_out"] is True
