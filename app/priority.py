"""Worklist priority. Blockers keep a member off the call list entirely; score orders the rest."""
from datetime import datetime


def blockers(g: dict) -> list[str]:
    reasons = []
    if g.get("deceased_date"):
        reasons.append("deceased")
    if g.get("opted_out"):
        reasons.append("opted_out")
    if not g.get("phone"):
        reasons.append("no_valid_phone")
    elif g.get("last_contact_outcome") == "wrong_number":
        # Calling a known-wrong number wastes the call and risks disclosing PHI to a stranger.
        reasons.append("phone_needs_verification")
    if not any(v["status"] == "open" for v in g["gaps"].values()):
        reasons.append("no_open_gaps")
    return reasons


def score(g: dict, now: datetime) -> tuple[float, list[str]]:
    open_gaps = [m for m, v in g["gaps"].items() if v["status"] == "open"]
    s = 3.0 * len(open_gaps)
    reasons = [f"{len(open_gaps)} open gap(s): {', '.join(open_gaps)}"]
    risk = g.get("risk_score") or 0.0
    s += risk
    reasons.append(f"risk {risk:g}")
    if not g.get("last_contact_at"):
        s += 3
        reasons.append("never contacted")
    else:
        days = (now - datetime.fromisoformat(g["last_contact_at"])).days
        if days >= 30:
            s += 2
            reasons.append(f"last contact {days}d ago")
        elif days >= 14:
            s += 1
            reasons.append(f"last contact {days}d ago")
        elif days < 7:
            s -= 2
            reasons.append(f"contacted {max(days, 0)}d ago, give it a rest")
    return round(s, 2), reasons


def rank(members: list[dict], now: datetime) -> tuple[list[dict], dict[str, int]]:
    ranked, blocked = [], {}
    for g in members:
        b = blockers(g)
        if b:
            for r in b:
                blocked[r] = blocked.get(r, 0) + 1
            continue
        s, reasons = score(g, now)
        ranked.append({**g, "priority": s, "priority_reasons": reasons})
    ranked.sort(key=lambda m: (-m["priority"], -(m.get("risk_score") or 0), m["mbr_id"]))
    return ranked, blocked
