import re
from datetime import date, datetime, timedelta, timezone
from zoneinfo import ZoneInfo

from app.config import TenantConfig

MBR_ID_RE = re.compile(r"^SYN-M-\d{6}$")
OPT_OUT_TRUE = {"y", "yes", "true", "1"}
OPT_OUT_FALSE = {"n", "no", "false", "0"}


class RejectRecord(ValueError):
    pass


def to_utc_iso(dt: datetime) -> str:
    return dt.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def parse_ts(value: str | None, default_tz: str) -> tuple[datetime | None, bool]:
    """Returns (aware UTC datetime, tz_was_assumed)."""
    if value in (None, ""):
        return None, False
    try:
        dt = datetime.fromisoformat(value)
    except ValueError:
        raise RejectRecord(f"unparseable timestamp") from None
    if dt.tzinfo is None:
        return dt.replace(tzinfo=ZoneInfo(default_tz)).astimezone(timezone.utc), True
    return dt.astimezone(timezone.utc), False


def normalize_phone(value: str | None) -> tuple[str | None, str | None]:
    """Returns (E.164 phone or None, flag or None). Never guesses a missing area code."""
    if not value or not value.strip() or value.strip().upper() == "N/A":
        return None, "phone_missing"
    digits = re.sub(r"\D", "", value)
    if len(digits) == 11 and digits.startswith("1"):
        digits = digits[1:]
    if len(digits) != 10 or digits[0] in "01" or len(set(digits)) == 1:
        return None, "phone_invalid"
    return f"+1{digits}", None


def parse_opt_out(value: str | None) -> tuple[bool, str | None]:
    """Blank = no preference recorded (contactable). Unrecognised values fail safe to opted out."""
    v = (value or "").strip().lower()
    if v in OPT_OUT_TRUE:
        return True, None
    if v in OPT_OUT_FALSE:
        return False, None
    if v == "":
        return False, "opt_out_blank"
    return True, "opt_out_unrecognised"


def normalize_member(row: dict, snapshot_date: str, cfg: TenantConfig) -> dict:
    mbr_id = (row.get("mbr_id") or "").strip()
    if not MBR_ID_RE.match(mbr_id):
        raise RejectRecord("missing or malformed mbr_id")
    flags: list[str] = []

    phone, phone_flag = normalize_phone(row.get("phone"))
    if phone_flag:
        flags.append(phone_flag)

    opted_out, opt_flag = parse_opt_out(row.get("outreach_opt_out"))
    if opt_flag:
        flags.append(opt_flag)

    last_contact, assumed = parse_ts(row.get("last_contact_at"), cfg.default_tz)
    if assumed:
        flags.append("tz_assumed")
    snapshot_end = datetime.fromisoformat(snapshot_date).replace(tzinfo=timezone.utc) + timedelta(days=1)
    if last_contact and last_contact > snapshot_end:
        # A contact logged after the export was taken cannot be real; it would also wrongly
        # push the member down the worklist as "recently contacted".
        flags.append("last_contact_after_snapshot")
        last_contact = None

    gaps = row.get("open_gaps") or []
    unknown = sorted(set(gaps) - cfg.measures)
    if unknown:
        flags.append("unknown_measure")

    deceased = row.get("deceased_date")
    if deceased:
        date.fromisoformat(deceased)

    return {
        "mbr_id": mbr_id,
        "first_name": (row.get("first_name") or "").strip() or None,
        "last_name": (row.get("last_name") or "").strip() or None,
        "birth_year": row.get("birth_year"),
        "preferred_language": row.get("preferred_language"),
        "phone": phone,
        "care_manager": (row.get("care_manager") or "").strip() or None,
        "risk_score": float(row["risk_score"]) if row.get("risk_score") is not None else None,
        "open_gaps": sorted(set(gaps) & cfg.measures),
        "last_contact_at": to_utc_iso(last_contact) if last_contact else None,
        "last_contact_outcome": row.get("last_contact_outcome"),
        "opted_out": opted_out,
        "deceased_date": deceased,
        "flags": sorted(flags),
    }


def normalize_claim(row: dict) -> dict:
    mbr_id = (row.get("mbr_id") or "").strip()
    if not MBR_ID_RE.match(mbr_id):
        raise RejectRecord("missing or malformed mbr_id")
    code = (row.get("code") or "").strip().upper()
    if not code:
        raise RejectRecord("missing claim code")
    try:
        service = date.fromisoformat(row["service_date"])
        received = date.fromisoformat(row["received_date"])
    except (KeyError, TypeError, ValueError):
        raise RejectRecord("missing or invalid claim dates") from None
    if service > received:
        raise RejectRecord("service_date after received_date")
    return {
        "mbr_id": mbr_id,
        "code": code,
        "service_date": service.isoformat(),
        "received_date": received.isoformat(),
        "note": (row.get("note") or "").strip().lower(),
    }
