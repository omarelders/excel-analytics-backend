"""
Content Calendar Router - Content calendar endpoints
"""
import json
import logging
import re
from datetime import datetime, timezone
from typing import Annotated, List, Optional

from fastapi import APIRouter, Depends, HTTPException, Query
from pydantic import BaseModel, Field, field_validator
from sqlalchemy import or_

from dependencies import get_current_user

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/api/content", tags=["content"], dependencies=[Depends(get_current_user)])

_ISO_DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")
PlatformItem = Annotated[str, Field(max_length=50)]


def _validate_calendar_date(val: str) -> str:
    if not isinstance(val, str) or not _ISO_DATE_RE.match(val):
        raise ValueError("Date must be in YYYY-MM-DD format")
    try:
        datetime.strptime(val, "%Y-%m-%d")
    except ValueError as exc:
        raise ValueError(f"Invalid calendar date: {val}") from exc
    return val


def _iso_utc(dt: Optional[datetime]) -> Optional[str]:
    if dt is None:
        return None
    if dt.tzinfo is not None:
        return dt.astimezone(timezone.utc).isoformat().replace("+00:00", "Z")
    return dt.isoformat() + "Z"


def _owner_filter(query, model, current_user: dict):
    owner_col = getattr(model, "owner_id", None)
    if owner_col is None:
        return query
    if current_user.get("is_admin") or current_user.get("role") == "admin":
        return query.filter(or_(owner_col == current_user["id"], owner_col.is_(None)))
    return query.filter(owner_col == current_user["id"])


def _parse_platforms(raw: Optional[str]) -> list:
    if not raw:
        return []
    try:
        parsed = json.loads(raw)
        return parsed if isinstance(parsed, list) else []
    except (json.JSONDecodeError, TypeError):
        return []


class ContentItemCreate(BaseModel):
    date: str = Field(..., max_length=50, pattern=r"^\d{4}-\d{2}-\d{2}$")
    title: str = Field(..., min_length=1, max_length=255)
    type: str = Field("video", max_length=50)
    platforms: List[PlatformItem] = Field(default_factory=list, max_length=20)
    status: str = Field("To Shoot", max_length=50)
    visualIdea: Optional[str] = Field(None, max_length=10000)

    @field_validator("date")
    @classmethod
    def check_date(cls, v: str) -> str:
        return _validate_calendar_date(v)


class ContentItemUpdate(BaseModel):
    date: Optional[str] = Field(None, max_length=50, pattern=r"^\d{4}-\d{2}-\d{2}$")
    title: Optional[str] = Field(None, min_length=1, max_length=255)
    type: Optional[str] = Field(None, max_length=50)
    platforms: Optional[List[PlatformItem]] = Field(None, max_length=20)
    status: Optional[str] = Field(None, max_length=50)
    visualIdea: Optional[str] = Field(None, max_length=10000)

    @field_validator("date")
    @classmethod
    def check_date(cls, v: Optional[str]) -> Optional[str]:
        if v is None:
            return None
        return _validate_calendar_date(v)


@router.get("")
def get_content_items(
    date_from: Optional[str] = None,
    date_to: Optional[str] = None,
    limit: int = Query(100, ge=1, le=500),
    offset: int = Query(0, ge=0),
    current_user: dict = Depends(get_current_user),
):
    """Returns content calendar items owned by the user, optionally filtered by date range."""
    from database import SessionLocal, ContentItem

    if date_from is not None:
        try:
            _validate_calendar_date(date_from)
        except ValueError:
            raise HTTPException(status_code=400, detail="Invalid date_from. Use YYYY-MM-DD")
    if date_to is not None:
        try:
            _validate_calendar_date(date_to)
        except ValueError:
            raise HTTPException(status_code=400, detail="Invalid date_to. Use YYYY-MM-DD")

    db = SessionLocal()
    try:
        query = _owner_filter(db.query(ContentItem), ContentItem, current_user)

        if date_from:
            query = query.filter(ContentItem.date >= date_from)
        if date_to:
            query = query.filter(ContentItem.date <= date_to)

        total_count = query.count()
        items = query.order_by(ContentItem.date.asc(), ContentItem.id.asc()).offset(offset).limit(limit).all()

        result = []
        for item in items:
            result.append({
                "id": item.id,
                "date": item.date,
                "title": item.title,
                "type": item.content_type,
                "platforms": _parse_platforms(item.platforms),
                "status": item.status,
                "visualIdea": item.visual_idea,
                "created_at": _iso_utc(item.created_at),
                "updated_at": _iso_utc(item.updated_at),
            })

        return {
            "data": result,
            "count": len(result),
            "total": total_count,
            "limit": limit,
            "offset": offset,
        }
    except HTTPException:
        raise
    except Exception:
        logger.exception("Error fetching content items")
        raise HTTPException(status_code=500, detail="Failed to fetch content items")
    finally:
        db.close()


@router.post("")
def create_content_item(
    item: ContentItemCreate,
    current_user: dict = Depends(get_current_user),
):
    """Create a new content calendar item."""
    from database import SessionLocal, ContentItem

    db = SessionLocal()
    try:
        item_kwargs = {
            "date": item.date,
            "title": item.title,
            "content_type": item.type,
            "platforms": json.dumps(item.platforms),
            "status": item.status,
            "visual_idea": item.visualIdea,
        }
        if hasattr(ContentItem, "owner_id"):
            item_kwargs["owner_id"] = current_user["id"]

        new_item = ContentItem(**item_kwargs)
        db.add(new_item)
        db.commit()
        db.refresh(new_item)

        return {
            "id": new_item.id,
            "date": new_item.date,
            "title": new_item.title,
            "type": new_item.content_type,
            "platforms": item.platforms,
            "status": new_item.status,
            "visualIdea": new_item.visual_idea,
            "created_at": _iso_utc(new_item.created_at),
            "updated_at": _iso_utc(new_item.updated_at),
        }
    except HTTPException:
        raise
    except Exception:
        db.rollback()
        logger.exception("Error creating content item")
        raise HTTPException(status_code=500, detail="Failed to create content item")
    finally:
        db.close()


@router.put("/{item_id}")
def update_content_item(
    item_id: int,
    item_update: ContentItemUpdate,
    current_user: dict = Depends(get_current_user),
):
    """Update an existing content calendar item."""
    from database import SessionLocal, ContentItem

    db = SessionLocal()
    try:
        item = (
            _owner_filter(db.query(ContentItem), ContentItem, current_user)
            .filter(ContentItem.id == item_id)
            .first()
        )
        if not item:
            raise HTTPException(status_code=404, detail="Content item not found")

        if item_update.date is not None:
            item.date = item_update.date
        if item_update.title is not None:
            item.title = item_update.title
        if item_update.type is not None:
            item.content_type = item_update.type
        if item_update.platforms is not None:
            item.platforms = json.dumps(item_update.platforms)
        if item_update.status is not None:
            item.status = item_update.status
        if item_update.visualIdea is not None:
            item.visual_idea = item_update.visualIdea

        item.updated_at = datetime.utcnow()
        db.commit()
        db.refresh(item)

        return {
            "id": item.id,
            "date": item.date,
            "title": item.title,
            "type": item.content_type,
            "platforms": _parse_platforms(item.platforms),
            "status": item.status,
            "visualIdea": item.visual_idea,
            "created_at": _iso_utc(item.created_at),
            "updated_at": _iso_utc(item.updated_at),
        }
    except HTTPException:
        raise
    except Exception:
        db.rollback()
        logger.exception("Error updating content item id=%s", item_id)
        raise HTTPException(status_code=500, detail="Failed to update content item")
    finally:
        db.close()


@router.delete("/{item_id}")
def delete_content_item(
    item_id: int,
    current_user: dict = Depends(get_current_user),
):
    """Delete a content calendar item permanently."""
    from database import SessionLocal, ContentItem

    db = SessionLocal()
    try:
        item = (
            _owner_filter(db.query(ContentItem), ContentItem, current_user)
            .filter(ContentItem.id == item_id)
            .first()
        )
        if not item:
            raise HTTPException(status_code=404, detail="Content item not found")

        db.delete(item)
        db.commit()

        return {"message": "Content item deleted successfully", "id": item_id}
    except HTTPException:
        raise
    except Exception:
        db.rollback()
        logger.exception("Error deleting content item id=%s", item_id)
        raise HTTPException(status_code=500, detail="Failed to delete content item")
    finally:
        db.close()


@router.patch("/{item_id}/move")
def move_content_item(
    item_id: int,
    new_date: str = Query(..., pattern=r"^\d{4}-\d{2}-\d{2}$"),
    current_user: dict = Depends(get_current_user),
):
    """Move a content item to a new date (for drag & drop)."""
    from database import SessionLocal, ContentItem

    try:
        _validate_calendar_date(new_date)
    except ValueError:
        raise HTTPException(status_code=422, detail="Invalid calendar date. Use YYYY-MM-DD")

    db = SessionLocal()
    try:
        item = (
            _owner_filter(db.query(ContentItem), ContentItem, current_user)
            .filter(ContentItem.id == item_id)
            .first()
        )
        if not item:
            raise HTTPException(status_code=404, detail="Content item not found")

        item.date = new_date
        item.updated_at = datetime.utcnow()
        db.commit()

        return {"message": "Content item moved", "id": item_id, "new_date": new_date}
    except HTTPException:
        raise
    except Exception:
        db.rollback()
        logger.exception("Error moving content item id=%s", item_id)
        raise HTTPException(status_code=500, detail="Failed to move content item")
    finally:
        db.close()
