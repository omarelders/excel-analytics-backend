"""
Shipments Router - All shipment-related endpoints
"""
import logging
import math
import os
import re
import uuid
import zipfile
from datetime import datetime, timedelta, timezone
from decimal import Decimal, ROUND_HALF_UP
from typing import Optional

from fastapi import APIRouter, Depends, File, HTTPException, Query, Request, UploadFile
from fastapi.concurrency import run_in_threadpool
from sqlalchemy import case, desc, func, or_
from sqlalchemy.exc import IntegrityError

from constants import CHANGEABLE_STATUSES, EXCLUDED_REVENUE_STATUSES, TARGET_STATUSES
from dependencies import get_current_user, limiter, require_admin

logger = logging.getLogger(__name__)

router = APIRouter(dependencies=[Depends(get_current_user)])

# Configuration
UPLOAD_DIR = "uploads"
MAX_FILE_SIZE_MB = 10
ALLOWED_EXTENSIONS = [".xlsx"]
_ISO_DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")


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


def _parse_iso_date_param(raw: str, param_name: str):
    if not _ISO_DATE_RE.match(raw):
        raise HTTPException(
            status_code=400, detail=f"Invalid {param_name} format. Use YYYY-MM-DD"
        )
    try:
        return datetime.strptime(raw, "%Y-%m-%d").date()
    except ValueError:
        raise HTTPException(
            status_code=400, detail=f"Invalid {param_name} format. Use YYYY-MM-DD"
        )


def _serialize_shipment(s) -> dict:
    return {
        "الكود": s.shipment_code,
        "التاريخ": _iso_utc(s.date),
        "العميل": s.client_name,
        "الفرع": s.branch_name,
        "الوصف": s.description,
        "الحالة": s.status,
        "اسم الراسل": s.sender_name,
        "مدينة الراسل": s.sender_city,
        "المستلم": s.recipient_name,
        "مدينة المستلم": s.recipient_city,
        "منطقة المستلم": s.recipient_area,
        "عنوان المستلم": s.recipient_address,
        "هاتف المستلم": s.recipient_phone,
        "موبايل المستلم": s.recipient_mobile,
        "قيمة الطرد": _to_float(s.amount),
        "الرسوم": _to_float(s.shipping_fee),
        "صافي سعر الطرد": _to_float(s.net_price),
        "القيمة الإجمالية": _to_float(s.total_value),
        "نوع السعر": s.price_type,
        "الوزن": _to_float(s.weight),
        "عدد القطع": s.pieces_count,
        "ملاحظات": s.notes,
    }


def _apply_search_filter(query, Shipment, raw_search: str):
    search_term = f"%{_escape_ilike(raw_search)}%"
    return query.filter(
        or_(
            Shipment.shipment_code.ilike(search_term, escape="\\"),
            Shipment.client_name.ilike(search_term, escape="\\"),
            Shipment.recipient_name.ilike(search_term, escape="\\"),
            Shipment.recipient_city.ilike(search_term, escape="\\"),
            Shipment.description.ilike(search_term, escape="\\"),
        )
    )


@router.get("/shipments")
def get_shipments(
    limit: int = Query(20, ge=1, le=100),
    offset: int = Query(0, ge=0),
    search: Optional[str] = Query(None, max_length=200),
    status: Optional[str] = None,
    date_from: Optional[str] = None,
    date_to: Optional[str] = None,
):
    from database import SessionLocal, Shipment

    from_date = _parse_iso_date_param(date_from, "date_from") if date_from else None
    to_date = _parse_iso_date_param(date_to, "date_to") if date_to else None

    db = SessionLocal()
    try:
        query = db.query(Shipment).filter(Shipment.is_deleted == False)

        if search:
            query = _apply_search_filter(query, Shipment, search)

        if status:
            query = query.filter(Shipment.status == status)

        if from_date is not None:
            from_dt = datetime(from_date.year, from_date.month, from_date.day)
            query = query.filter(Shipment.date >= from_dt)

        if to_date is not None:
            to_dt_excl = datetime(to_date.year, to_date.month, to_date.day) + timedelta(days=1)
            query = query.filter(Shipment.date < to_dt_excl)

        total_count = query.count()
        shipments = (
            query.order_by(Shipment.date.desc(), Shipment.id.desc())
            .offset(offset)
            .limit(limit)
            .all()
        )
        result = [_serialize_shipment(s) for s in shipments]

        return {
            "data": result,
            "count": len(result),
            "total": total_count,
            "limit": limit,
            "offset": offset,
        }
    finally:
        db.close()


@router.delete("/shipments/{shipment_code}")
def delete_shipment(
    shipment_code: str,
    current_user: dict = Depends(require_admin),
):
    """Soft delete a specific shipment by its code (Admin only)."""
    from database import SessionLocal, Shipment

    db = SessionLocal()
    try:
        shipment = db.query(Shipment).filter(
            Shipment.shipment_code == shipment_code,
            Shipment.is_deleted == False,
        ).first()
        if not shipment:
            raise HTTPException(status_code=404, detail="Shipment not found")

        shipment.is_deleted = True
        shipment.deleted_at = datetime.utcnow()
        db.commit()
        return {"message": "Shipment deleted successfully", "deleted_code": shipment_code}
    except HTTPException:
        raise
    except Exception:
        db.rollback()
        logger.exception("Error deleting shipment code=%s", shipment_code)
        raise HTTPException(status_code=500, detail="Failed to delete shipment")
    finally:
        db.close()


@router.post("/shipments/{shipment_code}/restore")
def restore_shipment(
    shipment_code: str,
    current_user: dict = Depends(require_admin),
):
    """Restore the most recently soft-deleted shipment if no active duplicate exists (Admin only)."""
    from database import SessionLocal, Shipment

    db = SessionLocal()
    try:
        active_exists = (
            db.query(Shipment.id)
            .filter(
                Shipment.shipment_code == shipment_code,
                Shipment.is_deleted == False,
            )
            .first()
        )
        if active_exists is not None:
            raise HTTPException(
                status_code=409,
                detail="An active shipment with this code already exists",
            )

        shipment = (
            db.query(Shipment)
            .filter(
                Shipment.shipment_code == shipment_code,
                Shipment.is_deleted == True,
            )
            .order_by(Shipment.deleted_at.desc(), Shipment.id.desc())
            .first()
        )
        if not shipment:
            raise HTTPException(status_code=404, detail="Deleted shipment not found")

        shipment.is_deleted = False
        shipment.deleted_at = None
        db.commit()

        return {"message": "Shipment restored successfully", "restored_code": shipment_code}
    except HTTPException:
        raise
    except IntegrityError:
        db.rollback()
        raise HTTPException(
            status_code=409,
            detail="An active shipment with this code already exists",
        )
    except Exception:
        db.rollback()
        logger.exception("Error restoring shipment code=%s", shipment_code)
        raise HTTPException(status_code=500, detail="Failed to restore shipment")
    finally:
        db.close()


@router.get("/shipments/deleted")
def get_deleted_shipments(
    limit: int = Query(50, ge=1, le=100),
    offset: int = Query(0, ge=0),
):
    """Returns list of soft-deleted shipments for recovery."""
    from database import SessionLocal, Shipment

    db = SessionLocal()
    try:
        query = db.query(Shipment).filter(Shipment.is_deleted == True)

        total_count = query.count()
        shipments = (
            query.order_by(Shipment.deleted_at.desc(), Shipment.id.desc())
            .offset(offset)
            .limit(limit)
            .all()
        )

        result = [
            {
                "الكود": s.shipment_code,
                "التاريخ": _iso_utc(s.date),
                "العميل": s.client_name,
                "الوصف": s.description,
                "الحالة": s.status,
                "المستلم": s.recipient_name,
                "مدينة المستلم": s.recipient_city,
                "قيمة الطرد": _to_float(s.amount),
                "تاريخ الحذف": _iso_utc(s.deleted_at),
            }
            for s in shipments
        ]

        return {
            "data": result,
            "count": len(result),
            "total": total_count,
            "limit": limit,
            "offset": offset,
        }
    finally:
        db.close()


@router.get("/shipments/days")
def get_shipping_days():
    """Returns list of unique shipping dates (most recent first)."""
    from database import SessionLocal, Shipment

    db = SessionLocal()
    try:
        dates = (
            db.query(func.distinct(func.date(Shipment.date)))
            .filter(Shipment.date.isnot(None))
            .filter(Shipment.is_deleted == False)
            .order_by(func.date(Shipment.date).desc())
            .limit(100)
            .all()
        )

        return {"days": [str(d[0]) for d in dates if d[0]]}
    finally:
        db.close()


@router.get("/shipments/by-day")
def get_shipments_by_day(
    date: str,
    limit: int = Query(100, ge=1, le=500),
    offset: int = Query(0, ge=0),
):
    """Returns orders for a specific date (YYYY-MM-DD format) with pagination."""
    from database import SessionLocal, Shipment

    target_date = _parse_iso_date_param(date, "date")

    db = SessionLocal()
    try:
        day_start = datetime(target_date.year, target_date.month, target_date.day)
        day_end = day_start + timedelta(days=1)
        query = (
            db.query(Shipment)
            .filter(Shipment.date >= day_start, Shipment.date < day_end)
            .filter(Shipment.is_deleted == False)
        )
        total_count = query.count()
        shipments = (
            query.order_by(Shipment.id.desc()).offset(offset).limit(limit).all()
        )
        result = [_serialize_shipment(s) for s in shipments]

        return {
            "date": date,
            "count": len(result),
            "total": total_count,
            "limit": limit,
            "offset": offset,
            "data": result,
        }
    finally:
        db.close()


@router.get("/shipments/search")
def search_shipments_global(
    query: str = Query(..., max_length=200),
    limit: int = Query(50, ge=1, le=100),
):
    """Search shipments across all days by code, client, recipient, city, or description."""
    from database import SessionLocal, Shipment

    stripped = query.strip()
    if len(stripped) < 2:
        raise HTTPException(
            status_code=400, detail="Search query must be at least 2 characters"
        )

    db = SessionLocal()
    try:
        base_query = _apply_search_filter(
            db.query(Shipment).filter(Shipment.is_deleted == False),
            Shipment,
            stripped,
        )
        total_count = base_query.count()
        shipments = (
            base_query.order_by(Shipment.date.desc(), Shipment.id.desc())
            .limit(limit)
            .all()
        )
        result = [_serialize_shipment(s) for s in shipments]

        return {
            "query": stripped,
            "count": len(result),
            "total": total_count,
            "data": result,
        }
    finally:
        db.close()


@router.get("/shipments/autocomplete")
def autocomplete_shipments(
    query: str = Query(..., max_length=200),
    limit: int = Query(10, ge=1, le=100),
):
    """
    Autocomplete search for code, client, recipient, and city.
    Returns categorized suggestions whose category counts match the truncated result.
    """
    from database import SessionLocal, Shipment

    stripped = query.strip()
    if not stripped:
        return {"suggestions": [], "categories": {}}

    db = SessionLocal()
    try:
        search_pattern = f"%{_escape_ilike(stripped)}%"
        per_cat = max(1, min(limit, 25))

        suggestions = []
        category_labels = {
            "code": "الكود",
            "client": "العميل",
            "recipient": "المستلم",
            "city": "المدينة",
        }

        def add_suggestions(field: str, type_name: str):
            remaining = limit - len(suggestions)
            if remaining <= 0:
                return
            col = getattr(Shipment, field)
            results = (
                db.query(col)
                .filter(Shipment.is_deleted == False)
                .filter(col.ilike(search_pattern, escape="\\"))
                .distinct()
                .limit(min(per_cat, remaining))
                .all()
            )
            for r in results:
                val = r[0]
                if val:
                    suggestions.append({
                        "value": str(val),
                        "type": type_name,
                        "count": "",
                    })

        add_suggestions("shipment_code", "code")
        add_suggestions("client_name", "client")
        add_suggestions("recipient_name", "recipient")
        add_suggestions("recipient_city", "city")

        truncated = suggestions[:limit]
        categories = {}
        for item in truncated:
            t = item["type"]
            if t not in categories:
                categories[t] = {"label": category_labels[t], "count": 0}
            categories[t]["count"] += 1

        return {
            "query": stripped,
            "suggestions": truncated,
            "categories": categories,
        }
    except Exception:
        logger.exception("Autocomplete error")
        raise HTTPException(status_code=500, detail="Autocomplete search failed")
    finally:
        db.close()


@router.get("/api/analytics")
def get_analytics(
    date_from: Optional[str] = None,
    date_to: Optional[str] = None,
):
    """
    Aggregated analytics data for the dashboard (supports optional YYYY-MM-DD date range):
    - Status distribution
    - Top cities
    - Daily trend
    - Summary stats
    """
    from database import SessionLocal, Shipment

    from_dt = None
    to_dt_excl = None
    if date_from:
        parsed_from = _parse_iso_date_param(date_from, "date_from")
        from_dt = datetime(parsed_from.year, parsed_from.month, parsed_from.day)
    if date_to:
        parsed_to = _parse_iso_date_param(date_to, "date_to")
        to_dt_excl = datetime(parsed_to.year, parsed_to.month, parsed_to.day) + timedelta(days=1)

    base_filters = [Shipment.is_deleted == False]
    if from_dt is not None:
        base_filters.append(Shipment.date >= from_dt)
    if to_dt_excl is not None:
        base_filters.append(Shipment.date < to_dt_excl)

    db = SessionLocal()
    try:
        revenue_cond = or_(
            Shipment.status.is_(None),
            Shipment.status.notin_(EXCLUDED_REVENUE_STATUSES),
        )
        summary_row = (
            db.query(
                func.count(Shipment.id).label("total_shipments"),
                func.sum(case((revenue_cond, Shipment.amount), else_=0)).label("total_value"),
                func.sum(case((Shipment.status == "تم التسليم", 1), else_=0)).label("delivered_count"),
                func.count(
                    func.distinct(
                        case(
                            ((Shipment.client_name.isnot(None)) & (Shipment.client_name != ""), Shipment.client_name),
                            else_=None,
                        )
                    )
                ).label("unique_clients"),
                func.count(
                    func.distinct(
                        case(
                            ((Shipment.recipient_city.isnot(None)) & (Shipment.recipient_city != ""), Shipment.recipient_city),
                            else_=None,
                        )
                    )
                ).label("unique_cities"),
            )
            .filter(*base_filters)
            .first()
        )

        total_shipments = int(summary_row.total_shipments or 0) if summary_row else 0
        total_value = float(
            Decimal(str((summary_row.total_value if summary_row else 0) or 0)).quantize(
                Decimal("0.01"), rounding=ROUND_HALF_UP
            )
        )
        delivered_count = int(summary_row.delivered_count or 0) if summary_row else 0
        unique_clients = int(summary_row.unique_clients or 0) if summary_row else 0
        unique_cities = int(summary_row.unique_cities or 0) if summary_row else 0

        delivery_rate = 0
        if total_shipments > 0:
            delivery_rate = round((delivered_count / total_shipments) * 100, 1)

        top_client_data = (
            db.query(
                Shipment.client_name,
                func.count(Shipment.id).label("count"),
            )
            .filter(
                *base_filters,
                Shipment.client_name.isnot(None),
                Shipment.client_name != "",
            )
            .group_by(Shipment.client_name)
            .order_by(desc("count"))
            .first()
        )

        status_dist = (
            db.query(
                Shipment.status,
                func.count(Shipment.id).label("count"),
            )
            .filter(*base_filters)
            .group_by(Shipment.status)
            .order_by(func.count(Shipment.id).desc())
            .all()
        )

        status_distribution = [
            {"status": s[0], "count": s[1]} for s in status_dist if s[0]
        ]

        cities_dist = (
            db.query(
                Shipment.recipient_city,
                func.count(Shipment.id).label("count"),
            )
            .filter(*base_filters, Shipment.recipient_city.isnot(None))
            .group_by(Shipment.recipient_city)
            .order_by(desc("count"))
            .limit(10)
            .all()
        )

        top_cities = [{"city": c[0], "count": c[1]} for c in cities_dist]

        daily_trends_data = (
            db.query(
                func.date(Shipment.date).label("date"),
                func.count(Shipment.id).label("count"),
            )
            .filter(*base_filters, Shipment.date.isnot(None))
            .group_by(func.date(Shipment.date))
            .order_by(func.date(Shipment.date).desc())
            .limit(30)
            .all()
        )

        daily_trends_data = list(reversed(daily_trends_data))
        daily_trends = [{"date": str(d[0]), "count": d[1]} for d in daily_trends_data]

        return {
            "summary": {
                "total_shipments": total_shipments,
                "total_value": total_value,
                "delivery_rate": delivery_rate,
                "delivered_count": delivered_count,
                "top_client": top_client_data[0] if top_client_data else None,
                "top_client_count": top_client_data[1] if top_client_data else 0,
                "unique_clients": unique_clients,
                "unique_cities": unique_cities,
            },
            "status_distribution": status_distribution,
            "top_cities": top_cities,
            "daily_trends": daily_trends,
        }
    except Exception:
        logger.exception("Analytics error")
        raise HTTPException(status_code=500, detail="Failed to fetch analytics")
    finally:
        db.close()


@router.patch("/shipments/{shipment_code}/status")
def update_shipment_status(shipment_code: str, new_status: str):
    """Update the status of a shipment. Only allows specific target statuses."""
    from database import SessionLocal, Shipment

    if new_status not in TARGET_STATUSES:
        raise HTTPException(
            status_code=400,
            detail=f"Invalid target status. Allowed: {', '.join(TARGET_STATUSES)}",
        )

    db = SessionLocal()
    try:
        shipment = db.query(Shipment).filter(
            Shipment.shipment_code == shipment_code,
            Shipment.is_deleted == False,
        ).first()
        if not shipment:
            raise HTTPException(status_code=404, detail="Shipment not found")

        old_status = shipment.status
        shipment.status = new_status
        db.commit()

        return {
            "success": True,
            "shipment_code": shipment_code,
            "old_status": old_status,
            "new_status": new_status,
        }
    except HTTPException:
        raise
    except Exception:
        db.rollback()
        logger.exception("Error updating shipment status code=%s", shipment_code)
        raise HTTPException(status_code=500, detail="Failed to update status")
    finally:
        db.close()


@router.patch("/shipments/{shipment_code}")
def update_shipment(
    shipment_code: str,
    amount: Optional[float] = None,
    description: Optional[str] = None,
    current_user: dict = Depends(require_admin),
):
    """Update shipment amount and/or description (Admin only)."""
    from database import SessionLocal, Shipment

    if amount is None and description is None:
        raise HTTPException(
            status_code=400,
            detail="At least one field (amount or description) must be provided",
        )
    if amount is not None and (not math.isfinite(amount) or amount < 0):
        raise HTTPException(status_code=400, detail="Invalid amount")
    if description is not None and len(description) > 2000:
        raise HTTPException(status_code=400, detail="Description too long")

    db = SessionLocal()
    try:
        shipment = db.query(Shipment).filter(
            Shipment.shipment_code == shipment_code,
            Shipment.is_deleted == False,
        ).first()
        if not shipment:
            raise HTTPException(status_code=404, detail="Shipment not found")

        updated_fields = []
        if amount is not None:
            shipment.amount = amount
            updated_fields.append("amount")
        if description is not None:
            shipment.description = description
            updated_fields.append("description")

        db.commit()

        return {
            "success": True,
            "shipment_code": shipment_code,
            "updated_fields": updated_fields,
            "message": f"Successfully updated: {', '.join(updated_fields)}",
        }
    except HTTPException:
        raise
    except Exception:
        db.rollback()
        logger.exception("Error updating shipment code=%s", shipment_code)
        raise HTTPException(status_code=500, detail="Failed to update shipment")
    finally:
        db.close()


def _write_parse_and_save_shipments(file_path: str, filename: str, raw_bytes: bytes) -> dict:
    """Blocking upload pipeline executed off the asyncio event loop via threadpool."""
    from parser import parse_excel, validate_xlsx_zip_safety
    from database import SessionLocal
    import crud

    os.makedirs(UPLOAD_DIR, exist_ok=True)
    try:
        with open(file_path, "wb") as buffer:
            buffer.write(raw_bytes)

        validate_xlsx_zip_safety(file_path)
        parsed = parse_excel(file_path)
        parsed_data = parsed["preview_data"]

        db = SessionLocal()
        try:
            return crud.save_upload(db, filename, parsed_data)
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
async def upload_file(
    request: Request,
    file: UploadFile = File(...),
    current_user: dict = Depends(require_admin),
):
    import crud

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

    safe_filename = f"{uuid.uuid4().hex}{file_ext}"
    file_path = os.path.join(UPLOAD_DIR, safe_filename)
    raw_bytes = b"".join(chunks)

    try:
        result = await run_in_threadpool(
            _write_parse_and_save_shipments, file_path, filename, raw_bytes
        )
        return {
            "file_id": result["file_id"],
            "filename": filename,
            "status": "success",
            "message": "File uploaded and data inserted successfully!",
            "rows_inserted": result["inserted"],
            "duplicates_skipped": result["skipped_duplicates"],
        }
    except HTTPException:
        raise
    except (crud.UploadValidationError, ValueError, zipfile.BadZipFile) as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    except Exception:
        logger.exception("Unexpected error processing shipment upload")
        raise HTTPException(status_code=500, detail="Failed to process Excel file")


# ========== SHIPMENT FILES ENDPOINTS ==========

@router.get("/upload/files")
def get_uploaded_files(
    limit: int = Query(100, ge=1, le=500),
    offset: int = Query(0, ge=0),
):
    """Returns list of uploaded shipment files with active record counts."""
    from database import SessionLocal, UploadedFile, Shipment

    db = SessionLocal()
    try:
        total_count = db.query(UploadedFile).count()
        files = (
            db.query(UploadedFile)
            .order_by(UploadedFile.upload_date.desc(), UploadedFile.id.desc())
            .offset(offset)
            .limit(limit)
            .all()
        )
        file_ids = [f.id for f in files]
        counts = (
            dict(
                db.query(Shipment.file_id, func.count(Shipment.id))
                .filter(Shipment.is_deleted == False, Shipment.file_id.in_(file_ids))
                .group_by(Shipment.file_id)
                .all()
            )
            if file_ids
            else {}
        )

        result = [
            {
                "id": f.id,
                "filename": f.filename,
                "upload_date": _iso_utc(f.upload_date),
                "record_count": counts.get(f.id, 0),
            }
            for f in files
        ]

        return {
            "files": result,
            "count": len(result),
            "total": total_count,
            "limit": limit,
            "offset": offset,
        }
    finally:
        db.close()


@router.delete("/upload/files/{file_id}")
def delete_uploaded_file(file_id: int, current_user: dict = Depends(require_admin)):
    """Delete an uploaded file and all its shipments via bulk SQL delete - Admin only."""
    from database import SessionLocal, Shipment, UploadedFile

    db = SessionLocal()
    try:
        file = db.query(UploadedFile).filter(UploadedFile.id == file_id).first()
        if not file:
            raise HTTPException(status_code=404, detail="File not found")

        filename = file.filename
        db.query(Shipment).filter(Shipment.file_id == file_id).delete(
            synchronize_session=False
        )
        db.query(UploadedFile).filter(UploadedFile.id == file_id).delete(
            synchronize_session=False
        )
        db.commit()

        return {"message": f"Deleted file {filename} and its shipments", "file_id": file_id}
    except HTTPException:
        raise
    except Exception:
        db.rollback()
        logger.exception("Error deleting uploaded file id=%s", file_id)
        raise HTTPException(status_code=500, detail="Failed to delete file")
    finally:
        db.close()


@router.get("/shipments/file/{file_id}")
def get_shipments_by_file(
    file_id: int,
    limit: int = Query(50, ge=1, le=100),
    offset: int = Query(0, ge=0),
    search: Optional[str] = Query(None, max_length=200),
):
    """Get shipments belonging to a specific file."""
    from database import SessionLocal, Shipment, UploadedFile

    db = SessionLocal()
    try:
        file = db.query(UploadedFile).filter(UploadedFile.id == file_id).first()
        if not file:
            raise HTTPException(status_code=404, detail="File not found")

        query = db.query(Shipment).filter(
            Shipment.file_id == file_id,
            Shipment.is_deleted == False,
        )

        if search:
            query = _apply_search_filter(query, Shipment, search)

        total_count = query.count()
        shipments = query.order_by(Shipment.id.asc()).offset(offset).limit(limit).all()
        result = [_serialize_shipment(s) for s in shipments]

        return {
            "file_id": file_id,
            "filename": file.filename,
            "data": result,
            "total": total_count,
            "limit": limit,
            "offset": offset,
        }
    finally:
        db.close()
