"""Orchard SMS export: minimum-necessary CSV built from current golden records.

Columns are only what Orchard needs to send the right text and match delivery receipts:
- member_ref: vendor-scoped HMAC; not mbr_id, and not our API's member_key, so a leaked file
  can't be joined to our records or URLs.
- phone (E.164), first_name (greeting), message_variant (generic en/es reminder; other languages are excluded).
last_name and gap_details are deliberately omitted: gap names reveal a diabetes diagnosis.
"""
import csv
import hashlib
import hmac
import io

from app.config import member_key_secret
from app.priority import blockers

COLUMNS = ("member_ref", "phone", "first_name", "message_variant")
VENDOR = "orchard"
SUPPORTED_LANGUAGES = {"en", "es"}
CONSENT_ASSUMPTION = ("Pending compliance sign-off: not opted out is treated as permission to text. "
                      "If recorded SMS consent is required, members without it will be excluded.")
FORMULA_PREFIXES = ("=", "+", "-", "@", "\t", "\r")


def vendor_ref(tenant_id: str, mbr_id: str) -> str:
    return hmac.new(member_key_secret(), f"{VENDOR}:{tenant_id}:{mbr_id}".encode(), hashlib.sha256).hexdigest()[:20]


def safe_cell(value: str) -> str:
    """Neutralise spreadsheet formula injection in free-text fields."""
    return "'" + value if value.startswith(FORMULA_PREFIXES) else value


def build_export(tenant_id: str, members: list[dict]) -> tuple[list[dict], dict]:
    rows, excluded = [], {}
    for g in members:
        reasons = blockers(g)  # same contact rules as the worklist
        if not g.get("first_name"):
            reasons.append("no_first_name")
        lang = g.get("preferred_language") or "en"
        if lang not in SUPPORTED_LANGUAGES:
            # A text they can't read is worse than none; these stay on the care-manager call list.
            reasons.append("language_unsupported")
        if reasons:
            for r in reasons:
                excluded[r] = excluded.get(r, 0) + 1
            continue
        rows.append({
            "member_ref": vendor_ref(tenant_id, g["mbr_id"]),
            "phone": g["phone"],
            "first_name": safe_cell(g["first_name"]),
            "message_variant": f"gap_reminder_{lang}",
        })
    rows.sort(key=lambda r: r["member_ref"])
    variants: dict[str, int] = {}
    for r in rows:
        variants[r["message_variant"]] = variants.get(r["message_variant"], 0) + 1
    manifest = {
        "vendor": VENDOR, "tenant": tenant_id, "columns": list(COLUMNS),
        "members_considered": len(members), "rows_included": len(rows),
        "rows_excluded": len(members) - len(rows),
        "excluded_by_reason": dict(sorted(excluded.items())),
        "rows_by_variant": dict(sorted(variants.items())),
        "consent_basis": CONSENT_ASSUMPTION,
        "handover": "Controlled channel to Orchard only; never email or personal accounts.",
    }
    return rows, manifest


def to_csv(rows: list[dict]) -> str:
    buf = io.StringIO()
    writer = csv.DictWriter(buf, fieldnames=COLUMNS, lineterminator="\n")
    writer.writeheader()
    writer.writerows(rows)
    return buf.getvalue()
