from datetime import datetime, timezone

from app.priority import blockers, rank

NOW = datetime(2026, 12, 30, 12, 0, tzinfo=timezone.utc)


def m(mbr_id, gaps=("GSD",), risk=1.0, last=None, outcome=None, **kw):
    return {"mbr_id": mbr_id, "phone": "+16155550100", "risk_score": risk, "opted_out": False,
            "deceased_date": None, "last_contact_at": last, "last_contact_outcome": outcome,
            "gaps": {g: {"status": "open"} for g in gaps}, **kw}


def test_blockers():
    assert blockers(m("1", opted_out=True)) == ["opted_out"]
    assert blockers(m("1", deceased_date="2026-12-01")) == ["deceased"]
    assert blockers(m("1", phone=None)) == ["no_valid_phone"]
    assert blockers(m("1", outcome="wrong_number", last="2026-12-01T00:00:00Z")) == ["phone_needs_verification"]
    assert blockers(m("1", gaps=())) == ["no_open_gaps"]
    pending = m("1")
    pending["gaps"] = {"GSD": {"status": "reported_awaiting_claim"}}
    assert blockers(pending) == ["no_open_gaps"]


def test_more_open_gaps_ranks_first_then_never_contacted_then_stale():
    members = [
        m("a", gaps=("GSD",), last="2026-12-28T00:00:00Z"),        # 3 + 1 - 2 = 2
        m("b", gaps=("GSD", "EED"), last="2026-12-28T00:00:00Z"),  # 6 + 1 - 2 = 5
        m("c", gaps=("GSD",)),                                      # 3 + 1 + 3 = 7
        m("d", gaps=("GSD",), last="2026-10-01T00:00:00Z"),        # 3 + 1 + 2 = 6
        m("e", opted_out=True, gaps=("GSD", "EED")),
    ]
    ranked, blocked = rank(members, NOW)
    assert [r["mbr_id"] for r in ranked] == ["c", "d", "b", "a"]
    assert blocked == {"opted_out": 1}


def test_ties_break_on_risk_then_id():
    ranked, _ = rank([m("z", risk=1.0), m("y", risk=1.0), m("x", risk=0.5)], NOW)
    # x has lower risk so a lower score; y/z tie on score and risk, so id decides
    assert [r["mbr_id"] for r in ranked] == ["y", "z", "x"]
