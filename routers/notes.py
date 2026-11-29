"""
Notes Router - Notes/Ideas endpoints
"""
import base64
import binascii
import logging
from datetime import datetime, timezone
from typing import Literal, Optional

from fastapi import APIRouter, Depends, HTTPException, Query, Request
from pydantic import BaseModel, Field
from sqlalchemy import or_
from sqlalchemy.orm import defer

from dependencies import get_current_user, limiter

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/api/notes", tags=["notes"], dependencies=[Depends(get_current_user)])


class NoteCreate(BaseModel):
    title: str = Field(..., min_length=1, max_length=255)
    content: Optional[str] = Field(None, max_length=10000)
    audio_data: Optional[str] = Field(None, max_length=10_000_000)  # Base64 encoded audio
    audio_duration: Optional[float] = Field(None, ge=0, le=86400, allow_inf_nan=False)
    note_type: Literal["text", "voice"] = "text"
    color: str = Field("yellow", max_length=50)


class NoteUpdate(BaseModel):
    title: Optional[str] = Field(None, min_length=1, max_length=255)
    content: Optional[str] = Field(None, max_length=10000)
    audio_data: Optional[str] = Field(None, max_length=10_000_000)
    audio_duration: Optional[float] = Field(None, ge=0, le=86400, allow_inf_nan=False)
    color: Optional[str] = Field(None, max_length=50)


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


def _decode_audio_data(raw_audio: str) -> bytes:
    payload = raw_audio.strip()
    if payload.lower().startswith("data:audio/") and ";base64," in payload[:128]:
        _, payload = payload.split(";base64,", 1)
    if not payload:
        raise HTTPException(status_code=400, detail="Invalid audio data")
    try:
        decoded = base64.b64decode(payload, validate=True)
    except (binascii.Error, ValueError):
        raise HTTPException(status_code=400, detail="Invalid audio data")
    if not decoded:
        raise HTTPException(status_code=400, detail="Invalid audio data")
    return decoded


def _serialize_note(note, *, include_audio: bool, has_audio: Optional[bool] = None) -> dict:
    audio_present = bool(has_audio) if has_audio is not None else bool(note.audio_data)
    data = {
        "id": note.id,
        "title": note.title,
        "content": note.content,
        "note_type": note.note_type,
        "color": note.color,
        "is_favorite": note.is_favorite,
        "audio_duration": note.audio_duration,
        "has_audio": audio_present,
        "created_at": _iso_utc(note.created_at),
        "updated_at": _iso_utc(note.updated_at),
    }
    if include_audio and note.note_type == "voice" and note.audio_data:
        data["audio_data"] = base64.b64encode(note.audio_data).decode("utf-8")
    return data


@router.get("")
def get_notes(
    favorites_only: bool = False,
    include_audio: bool = Query(False),
    limit: int = Query(100, ge=1, le=100),
    offset: int = Query(0, ge=0),
    current_user: dict = Depends(get_current_user),
):
    """Returns list of notes owned by the current user (deferred audio by default)."""
    from database import SessionLocal, Note

    effective_limit = min(limit, 10) if include_audio else limit

    db = SessionLocal()
    try:
        base_query = _owner_filter(db.query(Note), Note, current_user)
        if favorites_only:
            base_query = base_query.filter(Note.is_favorite == True)

        total_count = base_query.count()

        result = []
        if include_audio:
            notes = (
                base_query.order_by(Note.created_at.desc())
                .offset(offset)
                .limit(effective_limit)
                .all()
            )
            for note in notes:
                result.append(_serialize_note(note, include_audio=True))
        else:
            rows = (
                _owner_filter(
                    db.query(Note, Note.audio_data.isnot(None).label("has_audio")).options(
                        defer(Note.audio_data)
                    ),
                    Note,
                    current_user,
                )
            )
            if favorites_only:
                rows = rows.filter(Note.is_favorite == True)
            rows = (
                rows.order_by(Note.created_at.desc())
                .offset(offset)
                .limit(effective_limit)
                .all()
            )
            for note, has_audio in rows:
                result.append(_serialize_note(note, include_audio=False, has_audio=bool(has_audio)))

        return {
            "data": result,
            "count": len(result),
            "total": total_count,
            "limit": effective_limit,
            "offset": offset,
        }
    finally:
        db.close()


@router.post("")
@limiter.limit("30/minute")
def create_note(
    request: Request,
    note: NoteCreate,
    current_user: dict = Depends(get_current_user),
):
    """Create a new note (text or voice)."""
    from database import SessionLocal, Note

    audio_bytes = None
    if note.audio_data is not None:
        if note.note_type != "voice":
            raise HTTPException(
                status_code=400, detail="Audio data is only allowed for voice notes"
            )
        audio_bytes = _decode_audio_data(note.audio_data)

    db = SessionLocal()
    try:
        now = datetime.utcnow()
        note_kwargs = {
            "title": note.title,
            "content": note.content,
            "audio_data": audio_bytes,
            "audio_duration": note.audio_duration,
            "note_type": note.note_type,
            "color": note.color,
            "is_favorite": False,
            "created_at": now,
            "updated_at": now,
        }
        if hasattr(Note, "owner_id"):
            note_kwargs["owner_id"] = current_user["id"]

        new_note = Note(**note_kwargs)
        db.add(new_note)
        db.commit()
        db.refresh(new_note)

        return _serialize_note(new_note, include_audio=True)
    except HTTPException:
        raise
    except Exception:
        db.rollback()
        logger.exception("Error creating note")
        raise HTTPException(status_code=500, detail="Failed to create note")
    finally:
        db.close()


@router.get("/{note_id}")
def get_note(note_id: int, current_user: dict = Depends(get_current_user)):
    """Get a single note by ID (including base64 audio for voice notes)."""
    from database import SessionLocal, Note

    db = SessionLocal()
    try:
        note = _owner_filter(db.query(Note), Note, current_user).filter(Note.id == note_id).first()
        if not note:
            raise HTTPException(status_code=404, detail="Note not found")

        return _serialize_note(note, include_audio=True)
    finally:
        db.close()


@router.put("/{note_id}")
def update_note(
    note_id: int,
    note_update: NoteUpdate,
    current_user: dict = Depends(get_current_user),
):
    """Update an existing note."""
    from database import SessionLocal, Note

    db = SessionLocal()
    try:
        note = _owner_filter(db.query(Note), Note, current_user).filter(Note.id == note_id).first()
        if not note:
            raise HTTPException(status_code=404, detail="Note not found")

        if note_update.audio_data is not None:
            if note.note_type != "voice":
                raise HTTPException(
                    status_code=400, detail="Audio data is only allowed for voice notes"
                )
            note.audio_data = _decode_audio_data(note_update.audio_data)

        if note_update.title is not None:
            note.title = note_update.title
        if note_update.content is not None:
            note.content = note_update.content
        if note_update.color is not None:
            note.color = note_update.color
        if note_update.audio_duration is not None:
            note.audio_duration = note_update.audio_duration

        note.updated_at = datetime.utcnow()
        db.commit()
        db.refresh(note)

        return _serialize_note(note, include_audio=True)
    except HTTPException:
        raise
    except Exception:
        db.rollback()
        logger.exception("Error updating note id=%s", note_id)
        raise HTTPException(status_code=500, detail="Failed to update note")
    finally:
        db.close()


@router.delete("/{note_id}")
def delete_note(note_id: int, current_user: dict = Depends(get_current_user)):
    """Delete a note permanently."""
    from database import SessionLocal, Note

    db = SessionLocal()
    try:
        note = _owner_filter(db.query(Note), Note, current_user).filter(Note.id == note_id).first()
        if not note:
            raise HTTPException(status_code=404, detail="Note not found")

        db.delete(note)
        db.commit()

        return {"message": "Note deleted successfully", "note_id": note_id}
    except HTTPException:
        raise
    except Exception:
        db.rollback()
        logger.exception("Error deleting note id=%s", note_id)
        raise HTTPException(status_code=500, detail="Failed to delete note")
    finally:
        db.close()


@router.patch("/{note_id}/favorite")
def toggle_note_favorite(note_id: int, current_user: dict = Depends(get_current_user)):
    """Toggle the favorite status of a note."""
    from database import SessionLocal, Note

    db = SessionLocal()
    try:
        note = _owner_filter(db.query(Note), Note, current_user).filter(Note.id == note_id).first()
        if not note:
            raise HTTPException(status_code=404, detail="Note not found")

        note.is_favorite = not note.is_favorite
        note.updated_at = datetime.utcnow()
        db.commit()

        return {
            "note_id": note_id,
            "is_favorite": note.is_favorite,
            "message": "Added to favorites" if note.is_favorite else "Removed from favorites",
        }
    except HTTPException:
        raise
    except Exception:
        db.rollback()
        logger.exception("Error toggling favorite on note id=%s", note_id)
        raise HTTPException(status_code=500, detail="Failed to toggle favorite")
    finally:
        db.close()
