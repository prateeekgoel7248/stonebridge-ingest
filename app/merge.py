"""Golden record = pure function of a member's source rows, claims and outcomes.

Because nothing is patched in place, replays and out-of-order arrival converge to the same result.
"""
from datetime import date

from app.config import TenantConfig

MEMBER_FIELDS = (
    "first_name", "last_name", "birth_year", "preferred_language", "phone", "care_manager",
    "risk_score", "open_gaps", "last_contact_at", "last_contact_outcome", "opted_out", "deceased_date",
)
OPT_OUT_OUTCOMES = {"do_not_contact"}


def merge_sources(sources: list[dict]) -> dict:
    """sources: [{"source", "rank", "event_time", "data"}]. Per field, latest event time wins;
    ties go to higher source rank. A null never overwrites a known value."""
    ordered = sorted(sources, key=lambda s: (s["event_time"], s["rank"]), reverse=True)
    merged: dict = {}
    for f in MEMBER_FIELDS:
        merged[f] = next((s["data"][f] for s in ordered if s["data"].get(f) is not None), None)
    merged["flags"] = sorted({fl for s in ordered[:1] for fl in s["data"].get("flags", [])})
    merged["source_event_time"] = ordered[0]["event_time"]
    return merged


def claim_closes(claim: dict, measure: str, cfg: TenantConfig) -> bool:
    if claim["note"] != cfg.closing_flag or claim.get("reversed"):
        return False
    if claim["code"] not in cfg.qualifying_codes.get(measure, ()):
        return False
    return cfg.measure_start <= date.fromisoformat(claim["service_date"]) <= cfg.measure_end


def build_golden(sources: list[dict], claims: list[dict], outcomes: list[dict], cfg: TenantConfig) -> dict:
    g = merge_sources(sources)
    flags = set(g["flags"])

    # Latest contact wins across the export and outcomes logged through our API.
    contacts = [(o["occurred_at"], o["outcome"]) for o in outcomes]
    if g["last_contact_at"]:
        contacts.append((g["last_contact_at"], g["last_contact_outcome"]))
    if contacts:
        g["last_contact_at"], g["last_contact_outcome"] = max(contacts)
    if any(o["outcome"] in OPT_OUT_OUTCOMES for o in outcomes):
        g["opted_out"] = True

    reported = {m for o in outcomes for m in o.get("reported_gaps", [])}
    gaps = {}
    for measure in sorted(set(g["open_gaps"] or []) | {m for c in claims for m in cfg.measures if claim_closes(c, m, cfg)}):
        closing = sorted(c["service_date"] for c in claims if claim_closes(c, measure, cfg))
        if closing:
            gaps[measure] = {"status": "closed", "closed_by_claim_service_date": closing[0]}
        elif measure in reported:
            gaps[measure] = {"status": "reported_awaiting_claim"}
        else:
            gaps[measure] = {"status": "open"}
    g["gaps"] = gaps
    del g["open_gaps"]

    if g["last_contact_outcome"] == "wrong_number":
        flags.add("phone_last_wrong_number")
    g["flags"] = sorted(flags)
    return g
