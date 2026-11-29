from datetime import date, datetime, timezone
import math
import re

import pandas as pd
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from database import Shipment, UploadedFile


class UploadValidationError(ValueError):
    """Raised when an uploaded shipment batch has no valid/unique rows to insert."""


_NUMERIC_TRAILING_ZERO_RE = re.compile(r"^\d+\.0+$")


def _to_mojibake(text: str) -> str:
    """Convert UTF-8 text to latin1-mojibake if needed."""
    if text is None:
        return ""
    try:
        return str(text).encode("utf-8").decode("latin1")
    except (UnicodeEncodeError, UnicodeDecodeError):
        return str(text)


def _normalize_header(value) -> str:
    """Normalize spacing and surrounding whitespace for resilient key matching."""
    if value is None:
        return ""
    return " ".join(str(value).strip().split())


def _build_row_lookup(row: dict) -> dict:
    """
    Build lookup keys for both normal and mojibake headers.
    This lets one importer accept files with either encoding style.
    """
    lookup = {}
    for raw_key, val in row.items():
        normalized = _normalize_header(raw_key)
        if not normalized:
            continue

        lookup[normalized] = val
        lookup[_to_mojibake(normalized)] = val
    return lookup


def _row_get(lookup: dict, key: str):
    normalized = _normalize_header(key)
    if normalized in lookup:
        return lookup[normalized]

    return lookup.get(_to_mojibake(normalized))


def save_upload(db: Session, filename: str, data: list, file_path: str = None):
    """
    Saves upload record and shipments to database.
    Uses transaction to ensure all-or-nothing insertion.
    Skips duplicate shipments based on shipment_code.
    """
    db_file = UploadedFile(filename=filename)
    db.add(db_file)
    db.flush()

    shipments_to_insert = []
    skipped_duplicates = 0

    keys = {
        "code": "\u0627\u0644\u0643\u0648\u062f",
        "date": "\u0627\u0644\u062a\u0627\u0631\u064a\u062e",
        "client_name": "\u0627\u0644\u0639\u0645\u064a\u0644",
        "branch_name": "\u0627\u0644\u0641\u0631\u0639",
        "status": "\u0627\u0644\u062d\u0627\u0644\u0629",
        "sender_name": "\u0627\u0633\u0645 \u0627\u0644\u0631\u0627\u0633\u0644",
        "sender_city": "\u0645\u062f\u064a\u0646\u0629 \u0627\u0644\u0631\u0627\u0633\u0644",
        "recipient_name": "\u0627\u0644\u0645\u0633\u062a\u0644\u0645",
        "recipient_city": "\u0645\u062f\u064a\u0646\u0629 \u0627\u0644\u0645\u0633\u062a\u0644\u0645",
        "recipient_area": "\u0645\u0646\u0637\u0642\u0629 \u0627\u0644\u0645\u0633\u062a\u0644\u0645",
        "recipient_address": "\u0639\u0646\u0648\u0627\u0646 \u0627\u0644\u0645\u0633\u062a\u0644\u0645",
        "recipient_phone": "\u0647\u0627\u062a\u0641 \u0627\u0644\u0645\u0633\u062a\u0644\u0645",
        "recipient_mobile": "\u0645\u0648\u0628\u0627\u064a\u0644 \u0627\u0644\u0645\u0633\u062a\u0644\u0645",
        "amount": "\u0642\u064a\u0645\u0629 \u0627\u0644\u0637\u0631\u062f",
        "shipping_fee": "\u0627\u0644\u0631\u0633\u0648\u0645",
        "net_price": "\u0635\u0627\u0641\u064a \u0633\u0639\u0631 \u0627\u0644\u0637\u0631\u062f",
        "total_value": "\u0627\u0644\u0642\u064a\u0645\u0629 \u0627\u0644\u0625\u062c\u0645\u0627\u0644\u064a\u0629",
        "price_type": "\u0646\u0648\u0639 \u0627\u0644\u0633\u0639\u0631",
        "weight": "\u0627\u0644\u0648\u0632\u0646",
        "pieces_count": "\u0639\u062f\u062f \u0627\u0644\u0642\u0637\u0639",
        "description": "\u0627\u0644\u0648\u0635\u0641",
        "notes": "\u0645\u0644\u0627\u062d\u0638\u0627\u062a",
    }

    # Collect candidate codes from incoming batch to avoid loading entire table into RAM
    candidate_codes = set()
    for row in data:
        row_lookup = _build_row_lookup(row)
        c = clean_str(_row_get(row_lookup, keys["code"]))
        if c:
            c = c.strip()
            if c:
                candidate_codes.add(c)

    existing_codes = set()
    if candidate_codes:
        codes_list = list(candidate_codes)
        BATCH_SIZE = 500
        for i in range(0, len(codes_list), BATCH_SIZE):
            batch = codes_list[i : i + BATCH_SIZE]
            rows = db.query(Shipment.shipment_code).filter(
                Shipment.shipment_code.in_(batch),
                Shipment.is_deleted == False,
            ).all()
            for r in rows:
                if r[0]:
                    existing_codes.add(str(r[0]).strip())

    for row in data:
        row_lookup = _build_row_lookup(row)

        row_status = clean_str(_row_get(row_lookup, keys["status"]))

        shipment_code = clean_str(_row_get(row_lookup, keys["code"]))
        shipment_code = shipment_code.strip() if shipment_code else None
        if not shipment_code:
            continue

        if shipment_code in existing_codes:
            skipped_duplicates += 1
            continue
        existing_codes.add(shipment_code)

        shipment = Shipment(
            file_id=db_file.id,
            shipment_code=shipment_code,
            date=parse_date(_row_get(row_lookup, keys["date"])),
            client_name=clean_str(_row_get(row_lookup, keys["client_name"])),
            branch_name=clean_str(_row_get(row_lookup, keys["branch_name"])),
            status=row_status,
            sender_name=clean_str(_row_get(row_lookup, keys["sender_name"])),
            sender_city=clean_str(_row_get(row_lookup, keys["sender_city"])),
            recipient_name=clean_str(_row_get(row_lookup, keys["recipient_name"])),
            recipient_city=clean_str(_row_get(row_lookup, keys["recipient_city"])),
            recipient_area=clean_str(_row_get(row_lookup, keys["recipient_area"])),
            recipient_address=clean_str(_row_get(row_lookup, keys["recipient_address"])),
            recipient_phone=clean_str(_row_get(row_lookup, keys["recipient_phone"])),
            recipient_mobile=clean_str(_row_get(row_lookup, keys["recipient_mobile"])),
            amount=clean_float(_row_get(row_lookup, keys["amount"])),
            shipping_fee=clean_float(_row_get(row_lookup, keys["shipping_fee"])),
            net_price=clean_float(_row_get(row_lookup, keys["net_price"])),
            total_value=clean_float(_row_get(row_lookup, keys["total_value"])),
            price_type=clean_str(_row_get(row_lookup, keys["price_type"])),
            weight=clean_float(_row_get(row_lookup, keys["weight"])),
            pieces_count=clean_int(_row_get(row_lookup, keys["pieces_count"])),
            description=clean_str(_row_get(row_lookup, keys["description"])),
            notes=clean_str(_row_get(row_lookup, keys["notes"])),
        )
        shipments_to_insert.append(shipment)

    if len(shipments_to_insert) == 0:
        db.rollback()
        raise UploadValidationError(
            "No valid shipments to upload. "
            f"Skipped duplicates: {skipped_duplicates}, "
            "and no rows with a valid shipment code remained."
        )

    try:
        db.add_all(shipments_to_insert)
        db.commit()
    except IntegrityError as exc:
        db.rollback()
        raise UploadValidationError(
            "One or more shipment codes already exist due to a concurrent upload. Please retry."
        ) from exc
    except Exception as exc:
        db.rollback()
        raise RuntimeError(f"Database error: {exc}. All changes rolled back.") from exc

    return {
        "file_id": db_file.id,
        "inserted": len(shipments_to_insert),
        "skipped_duplicates": skipped_duplicates,
    }


def _normalize_dt(dt: datetime) -> datetime:
    if dt.tzinfo is not None:
        return dt.astimezone(timezone.utc).replace(tzinfo=None)
    return dt


def parse_date(date_val):
    """
    Robustly parse date from various formats into naive UTC datetime.
    Handles pandas Timestamp, datetime, date, excel serial dates, and string dates.
    """
    if isinstance(date_val, bool):
        return None
    if date_val is None or pd.isna(date_val):
        return None

    if isinstance(date_val, pd.Timestamp):
        return _normalize_dt(date_val.to_pydatetime())

    if isinstance(date_val, datetime):
        return _normalize_dt(date_val)

    if isinstance(date_val, date):
        return datetime(date_val.year, date_val.month, date_val.day)

    if isinstance(date_val, (int, float)):
        if not math.isfinite(date_val):
            return None
        # Excel serial date fallback
        try:
            parsed = pd.to_datetime(date_val, unit="D", origin="1899-12-30")
            return None if pd.isna(parsed) else _normalize_dt(parsed.to_pydatetime())
        except Exception:
            return None

    if isinstance(date_val, str):
        date_val = date_val.strip()
        if not date_val:
            return None
        date_formats = [
            "%Y-%m-%d %H:%M:%S",
            "%Y-%m-%d",
            "%d-%m-%Y %H:%M:%S",
            "%d-%m-%Y",
            "%d/%m/%Y %H:%M:%S",
            "%d/%m/%Y",
        ]
        for fmt in date_formats:
            try:
                return datetime.strptime(date_val, fmt)
            except ValueError:
                continue
        try:
            parsed = pd.to_datetime(date_val, dayfirst=True)
            if not pd.isna(parsed):
                return _normalize_dt(parsed.to_pydatetime())
        except Exception:
            pass
        return None

    return None


def clean_float(val):
    if val is None or pd.isna(val):
        return 0.0
    try:
        if isinstance(val, str):
            val = val.replace(",", "").strip()
        res = float(val)
        return res if math.isfinite(res) else 0.0
    except (ValueError, TypeError, OverflowError):
        return 0.0


def clean_int(val):
    if val is None or pd.isna(val):
        return 0
    try:
        if isinstance(val, str):
            val = val.replace(",", "").strip()
        f = float(val)
        if not math.isfinite(f):
            return 0
        return int(f)
    except (ValueError, TypeError, OverflowError):
        return 0


def clean_str(val):
    if val is None or pd.isna(val):
        return None
    if isinstance(val, float):
        if not math.isfinite(val):
            return None
        if val.is_integer():
            return str(int(val))
    s = str(val).strip()
    if not s:
        return None
    if _NUMERIC_TRAILING_ZERO_RE.match(s):
        s = s.split(".", 1)[0]
    return s
