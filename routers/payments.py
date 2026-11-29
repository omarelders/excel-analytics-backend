"""
Payments Router - Payment processing endpoints
"""
import logging
import os
import uuid
import zipfile
from datetime import datetime, timezone
from decimal import Decimal, ROUND_HALF_UP
from typing import Optional

import pandas as pd
from fastapi import APIRouter, Depends, File, HTTPException, Query, Request, UploadFile
from fastapi.concurrency import run_in_threadpool
from sqlalchemy import func, or_

from dependencies import get_current_user, limiter, require_admin

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/payments", tags=["payments"], dependencies=[Depends(get_current_user)])

# Configuration
UPLOAD_DIR = "uploads"
MAX_FILE_SIZE_MB = 10
ALLOWED_EXTENSIONS = [".xlsx"]

_SUMMARY_LABELS = {
    "الإجمالي",
    "الاجمالي",
    "إجمالي",
    "اجمالي",
    "المجموع",
    "مجموع",
    "total",
    "totals",
    "grand total",
    "subtotal",
    "sum",
}

_RAW_COLUMN_MAP = {
    "المستحق": "amount_due",
    "الكود": "code",
    "التاريخ": "date",
    "الحالة": "status",
    "الفرع": "branch",
    "فرع المنشأ": "origin_branch",
    "الخدمة": "service",
    "اسم الراسل": "sender_name",
    "مدينة الراسل": "sender_city",
    "منطقة الراسل": "sender_area",
    "الرمز البريدي للراسل": "sender_postal_code",
    "الرقم المرجعي": "reference_number",
    "المستلم": "recipient_name",
    "مدينة المستلم": "recipient_city",
    "منطقة المستلم": "recipient_area",
    "عنوان المستلم": "recipient_address",
    "الرمز البريدي للمستلم": "recipient_postal_code",
    "هاتف المستلم": "recipient_phone",
    "موبايل المستلم": "recipient_mobile",
    "الوصف": "description",
    "الوزن": "weight",
    "عدد القطع": "pieces_count",
    "قيمة الطرد": "package_value",
    "الرسوم": "fees",
    "صافي سعر الطرد": "net_package_price",
    "القيمة الإجمالية": "total_value",
    "قيمة التسليم": "delivery_value",
    "الرسوم المحصلة": "collected_fees",
    "الرسوم المستحقة": "due_fees",
    "نوع الدفع": "payment_type",
    "نوع السعر": "price_type",
    "نوع التسليم": "delivery_type",
    "نوع المرتجع للراسل": "return_type",
    "مندوب الشحن": "shipping_agent",
    "تم التحصيل": "is_collected",
    "تم السداد للعميل": "paid_to_client",
    "ملاحظات": "notes",
    "امكانية فتح الطرد": "can_open_package",
    "العميل": "client_name",
    "سبب الإرجاع": "return_reason",
    "نوع الطلب": "order_type",
    "تاريخ التسليم/الإلغاء": "delivery_cancel_date",
    "قيمة المرتجع": "return_value",
    "عدد المحاولات": "attempts_count",
    "تاريخ التوصيل": "delivery_date",
    "تم الإلغاء": "is_cancelled",
    "تاريخ أخر حركة": "last_movement_date",
    "سداد مستحقات العملاء": "client_dues_payment",
}


def _iso_utc(dt: Optional[datetime]) -> Optional[str]:
    if dt is None:
        return None
    if dt.tzinfo is not None:
        return dt.astimezone(timezone.utc).isoformat().replace("+00:00", "Z")
    return dt.isoformat() + "Z"


def _escape_ilike(term: str) -> str:
    return term.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")


def _to_float(val) -> Optional[float]:
    if val is None:
        return None
    return float(val)


def _quantize_money(val) -> Decimal:
    return Decimal(str(val or 0)).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)


def _apply_payment_search(query, PaymentRecord, search: str):
    search_term = f"%{_escape_ilike(search)}%"
    return query.filter(
        or_(
            PaymentRecord.code.ilike(search_term, escape="\\"),
            PaymentRecord.recipient_name.ilike(search_term, escape="\\"),
            PaymentRecord.sender_name.ilike(search_term, escape="\\"),
            PaymentRecord.client_name.ilike(search_term, escape="\\"),
            PaymentRecord.reference_number.ilike(search_term, escape="\\"),
            PaymentRecord.description.ilike(search_term, escape="\\"),
        )
    )


@router.get("/files")
def get_payment_files(
    limit: int = Query(100, ge=1, le=500),
    offset: int = Query(0, ge=0),
):
    """Returns paginated list of uploaded payment files with active record counts."""
    from database import SessionLocal, PaymentFile, PaymentRecord

    db = SessionLocal()
    try:
        total_count = db.query(PaymentFile).count()
        files = (
            db.query(PaymentFile)
            .order_by(PaymentFile.upload_date.desc(), PaymentFile.id.desc())
            .offset(offset)
            .limit(limit)
            .all()
        )
        file_ids = [f.id for f in files]
        active_counts = (
            dict(
                db.query(PaymentRecord.file_id, func.count(PaymentRecord.id))
                .filter(
                    PaymentRecord.is_deleted == False,
                    PaymentRecord.file_id.in_(file_ids),
                )
                .group_by(PaymentRecord.file_id)
                .all()
            )
            if file_ids
            else {}
        )

        return {
            "files": [
                {
                    "id": f.id,
                    "filename": f.filename,
                    "upload_date": _iso_utc(f.upload_date),
                    "record_count": active_counts.get(f.id, 0),
                }
                for f in files
            ],
            "count": len(files),
            "total": total_count,
            "limit": limit,
            "offset": offset,
        }
    finally:
        db.close()


@router.delete("/files/{file_id}")
def delete_payment_file(file_id: int, current_user: dict = Depends(require_admin)):
    """Delete a payment file and all its records - Admin only."""
    from database import SessionLocal, PaymentFile, PaymentRecord

    db = SessionLocal()
    try:
        file = db.query(PaymentFile).filter(PaymentFile.id == file_id).first()
        if not file:
            raise HTTPException(status_code=404, detail="Payment file not found")

        filename = file.filename
        deleted_records = (
            db.query(PaymentRecord)
            .filter(PaymentRecord.file_id == file_id)
            .delete(synchronize_session=False)
        )
        db.query(PaymentFile).filter(PaymentFile.id == file_id).delete(
            synchronize_session=False
        )
        db.commit()

        logger.info("Deleted payment file id=%s (%d records)", file_id, deleted_records)

        return {
            "status": "success",
            "message": f"Deleted {filename} and {deleted_records} records",
        }
    except HTTPException:
        raise
    except Exception:
        db.rollback()
        logger.exception("Error deleting payment file id=%s", file_id)
        raise HTTPException(status_code=500, detail="Failed to delete payment file")
    finally:
        db.close()


@router.get("/files/{file_id}/data")
def get_payment_file_data(
    file_id: int,
    limit: int = Query(20, ge=1, le=100),
    offset: int = Query(0, ge=0),
    search: Optional[str] = Query(None, max_length=200),
):
    """Returns active records from a specific payment file with pagination, search, and stats."""
    from database import SessionLocal, PaymentFile, PaymentRecord

    db = SessionLocal()
    try:
        file = db.query(PaymentFile).filter(PaymentFile.id == file_id).first()
        if not file:
            raise HTTPException(status_code=404, detail="Payment file not found")

        query = db.query(PaymentRecord).filter(
            PaymentRecord.file_id == file_id,
            PaymentRecord.is_deleted == False,
        )
        if search:
            query = _apply_payment_search(query, PaymentRecord, search)

        total_count = query.count()

        totals_query = db.query(
            func.sum(PaymentRecord.delivery_value).label("total_delivery_value"),
            func.sum(PaymentRecord.due_fees).label("total_due_fees"),
            func.sum(PaymentRecord.net_package_price).label("total_net_package_price"),
            func.sum(PaymentRecord.amount_due).label("total_amount_due"),
        ).filter(
            PaymentRecord.file_id == file_id,
            PaymentRecord.is_deleted == False,
        )
        if search:
            totals_query = _apply_payment_search(totals_query, PaymentRecord, search)

        totals_result = totals_query.first()

        d_delivery = _quantize_money(totals_result.total_delivery_value)
        d_due_fees = _quantize_money(totals_result.total_due_fees)
        d_net_pkg = _quantize_money(totals_result.total_net_package_price)
        d_amount_due = _quantize_money(totals_result.total_amount_due)
        d_net_due = (d_delivery - d_due_fees).quantize(
            Decimal("0.01"), rounding=ROUND_HALF_UP
        )

        records = (
            query.order_by(PaymentRecord.id.desc()).offset(offset).limit(limit).all()
        )

        result = []
        for r in records:
            result.append({
                "المستحق": _to_float(r.amount_due),
                "الكود": r.code,
                "التاريخ": _iso_utc(r.date),
                "الحالة": r.status,
                "الفرع": r.branch,
                "فرع المنشأ": r.origin_branch,
                "الخدمة": r.service,
                "اسم الراسل": r.sender_name,
                "مدينة الراسل": r.sender_city,
                "منطقة الراسل": r.sender_area,
                "الرمز البريدي للراسل": r.sender_postal_code,
                "الرقم المرجعي": r.reference_number,
                "المستلم": r.recipient_name,
                "مدينة المستلم": r.recipient_city,
                "منطقة المستلم": r.recipient_area,
                "عنوان المستلم": r.recipient_address,
                "الرمز البريدي للمستلم": r.recipient_postal_code,
                "هاتف المستلم": r.recipient_phone,
                "موبايل المستلم": r.recipient_mobile,
                "الوصف": r.description,
                "الوزن": _to_float(r.weight),
                "عدد القطع": r.pieces_count,
                "قيمة الطرد": _to_float(r.package_value),
                "الرسوم": _to_float(r.fees),
                "صافي سعر الطرد": _to_float(r.net_package_price),
                "القيمة الإجمالية": _to_float(r.total_value),
                "قيمة التسليم": _to_float(r.delivery_value),
                "الرسوم المحصلة": _to_float(r.collected_fees),
                "الرسوم المستحقة": _to_float(r.due_fees),
                "نوع الدفع": r.payment_type,
                "نوع السعر": r.price_type,
                "نوع التسليم": r.delivery_type,
                "نوع المرتجع للراسل": r.return_type,
                "مندوب الشحن": r.shipping_agent,
                "تم التحصيل": r.is_collected,
                "تم السداد للعميل": r.paid_to_client,
                "ملاحظات": r.notes,
                "امكانية فتح الطرد": r.can_open_package,
                "العميل": r.client_name,
                "سبب الإرجاع": r.return_reason,
                "نوع الطلب": r.order_type,
                "تاريخ التسليم/الإلغاء": _iso_utc(r.delivery_cancel_date),
                "قيمة المرتجع": _to_float(r.return_value),
                "عدد المحاولات": r.attempts_count,
                "تاريخ التوصيل": _iso_utc(r.delivery_date),
                "تم الإلغاء": r.is_cancelled,
                "تاريخ أخر حركة": _iso_utc(r.last_movement_date),
                "سداد مستحقات العملاء": r.client_dues_payment,
            })

        return {
            "file_id": file_id,
            "filename": file.filename,
            "total": total_count,
            "count": len(result),
            "limit": limit,
            "offset": offset,
            "totals": {
                "delivery_value": float(d_delivery),
                "due_fees": float(d_due_fees),
                "net_package_price": float(d_net_pkg),
                "amount_due": float(d_amount_due),
                "net_due": float(d_net_due),
            },
            "data": result,
        }
    finally:
        db.close()


def _is_summary_or_blank_row(record_data: dict, has_any_raw_value: bool) -> bool:
    if not has_any_raw_value:
        return True
    code = record_data.get("code")
    recipient = record_data.get("recipient_name")
    ref_num = record_data.get("reference_number")
    if code and code.strip().lower() in _SUMMARY_LABELS:
        return True
    if not code and not recipient and not ref_num:
        return True
    if not code and recipient and recipient.strip().lower() in _SUMMARY_LABELS:
        return True
    return False


def _write_parse_and_save_payments(file_path: str, filename: str, raw_bytes: bytes) -> dict:
    """Blocking payment upload pipeline executed off the asyncio event loop via threadpool."""
    from database import SessionLocal, PaymentFile, PaymentRecord
    from parser import build_str_dtype_map, validate_xlsx_zip_safety
    import crud

    os.makedirs(UPLOAD_DIR, exist_ok=True)
    try:
        with open(file_path, "wb") as buffer:
            buffer.write(raw_bytes)

        validate_xlsx_zip_safety(file_path)

        try:
            header_df = pd.read_excel(file_path, engine="openpyxl", nrows=0)
            dtype_map = build_str_dtype_map(header_df.columns)
            df = pd.read_excel(
                file_path,
                engine="openpyxl",
                dtype=dtype_map if dtype_map else None,
            )
        except ValueError:
            raise
        except Exception as exc:
            raise ValueError(f"Invalid or unreadable Excel file: {exc}") from exc

        df.columns = [crud._normalize_header(c) for c in df.columns]
        df = df.loc[:, ~df.columns.duplicated()]

        column_map = {crud._normalize_header(k): v for k, v in _RAW_COLUMN_MAP.items()}
        matched_columns = [col for col in column_map if col in df.columns]

        if len(df) == 0 or not matched_columns:
            raise ValueError("Excel file contains no valid payment records")

        date_columns = {"date", "delivery_cancel_date", "delivery_date", "last_movement_date"}
        float_columns = {
            "amount_due",
            "weight",
            "package_value",
            "fees",
            "net_package_price",
            "total_value",
            "delivery_value",
            "collected_fees",
            "due_fees",
            "return_value",
        }
        int_columns = {"pieces_count", "attempts_count"}

        parsed_rows = []
        for _idx, row in df.iterrows():
            record_data = {}
            has_any_raw_value = False
            for arabic_col in matched_columns:
                attr_name = column_map[arabic_col]
                raw_val = row[arabic_col]
                if raw_val is not None and not pd.isna(raw_val) and str(raw_val).strip() != "":
                    has_any_raw_value = True

                if attr_name in date_columns:
                    value = crud.parse_date(raw_val)
                elif attr_name in float_columns:
                    value = crud.clean_float(raw_val)
                elif attr_name in int_columns:
                    value = crud.clean_int(raw_val)
                else:
                    value = crud.clean_str(raw_val)

                record_data[attr_name] = value

            if _is_summary_or_blank_row(record_data, has_any_raw_value):
                continue
            parsed_rows.append(record_data)

        if not parsed_rows:
            raise ValueError("Excel file contains no valid payment records")

        db = SessionLocal()
        try:
            payment_file = PaymentFile(
                filename=filename,
                record_count=len(parsed_rows),
            )
            db.add(payment_file)
            db.flush()

            records = [
                PaymentRecord(file_id=payment_file.id, **row_data)
                for row_data in parsed_rows
            ]
            db.add_all(records)
            db.commit()

            logger.info(
                "Payment upload completed file_id=%s rows_inserted=%d",
                payment_file.id,
                len(records),
            )
            return {
                "file_id": payment_file.id,
                "rows_inserted": len(records),
            }
        except Exception:
            db.rollback()
            raise
        finally:
            db.close()
    finally:
        if os.path.exists(file_path):
            try:
                os.remove(file_path)
            except OSError:
                pass


@router.post("/upload")
@limiter.limit("5/minute")
async def upload_payment_file(
    request: Request,
    file: UploadFile = File(...),
    current_user: dict = Depends(require_admin),
):
    """Upload and parse a payment Excel file (Admin only)."""
    filename = file.filename or ""
    file_ext = os.path.splitext(filename)[1].lower()
    if file_ext not in ALLOWED_EXTENSIONS:
        raise HTTPException(
            status_code=400,
            detail=f"Invalid file type. Only {', '.join(ALLOWED_EXTENSIONS)} files are allowed.",
        )

    CHUNK_SIZE = 64 * 1024
    max_bytes = MAX_FILE_SIZE_MB * 1024 * 1024
    total_bytes = 0
    first_chunk = True
    chunks = []

    while True:
        chunk = await file.read(CHUNK_SIZE)
        if not chunk:
            break
        total_bytes += len(chunk)
        if total_bytes > max_bytes:
            raise HTTPException(
                status_code=400,
                detail=f"File too large. Maximum size is {MAX_FILE_SIZE_MB}MB.",
            )
        if first_chunk:
            first_chunk = False
            if len(chunk) < 4 or not chunk.startswith(b"\x50\x4b\x03\x04"):
                raise HTTPException(
                    status_code=400,
                    detail="Invalid Excel file format. File signature mismatch.",
                )
        chunks.append(chunk)

    if total_bytes == 0:
        raise HTTPException(status_code=400, detail="Uploaded file is empty.")

    safe_filename = f"payment_{uuid.uuid4().hex}{file_ext}"
    file_path = os.path.join(UPLOAD_DIR, safe_filename)
    raw_bytes = b"".join(chunks)

    try:
        result = await run_in_threadpool(
            _write_parse_and_save_payments, file_path, filename, raw_bytes
        )
        return {
            "filename": filename,
            "status": "success",
            "message": "Payment file uploaded successfully!",
            "file_id": result["file_id"],
            "rows_inserted": result["rows_inserted"],
        }
    except HTTPException:
        raise
    except (ValueError, zipfile.BadZipFile) as exc:
        logger.warning("Rejected payment upload: %s", exc)
        raise HTTPException(status_code=400, detail=str(exc))
    except Exception:
        logger.exception("Database or processing error on payment upload")
        raise HTTPException(status_code=500, detail="Failed to process payment file")
