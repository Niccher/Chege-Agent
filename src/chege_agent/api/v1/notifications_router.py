import json
from typing import Any

from fastapi import APIRouter, Depends, HTTPException, Query
from pydantic import BaseModel, Field
from sqlalchemy import func
from sqlmodel import Session, select

from chege_agent.db.database import get_db_session
from chege_agent.db.models import Notification, utc_now

router = APIRouter(prefix="/notifications", tags=["notifications"])

_VALID_KINDS = {"info", "success", "warning", "danger"}


class CreateNotificationRequest(BaseModel):
    title: str = Field(default="", max_length=200)
    message: str = Field(..., min_length=1, max_length=4000)
    kind: str = Field(default="info")
    source: str = Field(default="ui", max_length=64)
    page: str = Field(default="", max_length=120)
    project_slug: str | None = Field(default=None, max_length=120)
    session_id: str | None = Field(default=None, max_length=120)
    run_id: str | None = Field(default=None, max_length=120)
    details: dict[str, Any] | None = None


class UpdateNotificationRequest(BaseModel):
    is_read: bool


def _serialize_notification(n: Notification) -> dict[str, Any]:
    details = None
    if n.details_json:
        try:
            details = json.loads(n.details_json)
        except Exception:
            details = {"raw": n.details_json}
    return {
        "id": n.id,
        "title": n.title,
        "message": n.message,
        "kind": n.kind,
        "source": n.source,
        "page": n.page,
        "project_slug": n.project_slug,
        "session_id": n.session_id,
        "run_id": n.run_id,
        "details": details,
        "is_read": bool(n.is_read),
        "read_at": n.read_at.isoformat() if n.read_at else None,
        "created_at": n.created_at.isoformat() if n.created_at else None,
    }


def _counts(db: Session) -> dict[str, int]:
    total = int(db.exec(select(func.count()).select_from(Notification)).one() or 0)
    unread = int(
        db.exec(
            select(func.count()).select_from(Notification).where(Notification.is_read == False)  # noqa: E712
        ).one()
        or 0
    )
    return {"total_count": total, "unread_count": unread, "read_count": max(0, total - unread)}


@router.get("")
def list_notifications(
    status: str = Query(default="all"),
    kind: str | None = Query(default=None),
    source: str | None = Query(default=None),
    q: str | None = Query(default=None),
    limit: int = Query(default=50, ge=1, le=200),
    offset: int = Query(default=0, ge=0),
    db: Session = Depends(get_db_session),
):
    stmt = select(Notification)
    if status == "unread":
        stmt = stmt.where(Notification.is_read == False)  # noqa: E712
    elif status == "read":
        stmt = stmt.where(Notification.is_read == True)  # noqa: E712
    if kind and kind in _VALID_KINDS:
        stmt = stmt.where(Notification.kind == kind)
    if source:
        stmt = stmt.where(Notification.source == source)

    rows = db.exec(stmt.order_by(Notification.created_at.desc())).all()
    if q and q.strip():
        needle = q.strip().lower()
        rows = [
            r
            for r in rows
            if needle in (r.title or "").lower()
            or needle in (r.message or "").lower()
            or needle in (r.source or "").lower()
            or needle in (r.page or "").lower()
            or needle in (r.project_slug or "").lower()
        ]
    page_rows = rows[offset : offset + limit]
    return {
        "notifications": [_serialize_notification(r) for r in page_rows],
        "filtered_count": len(rows),
        **_counts(db),
    }


@router.post("", status_code=201)
def create_notification(
    request: CreateNotificationRequest,
    db: Session = Depends(get_db_session),
):
    kind = request.kind.strip().lower() if request.kind else "info"
    if kind not in _VALID_KINDS:
        kind = "info"
    rec = Notification(
        title=(request.title or "").strip(),
        message=request.message.strip(),
        kind=kind,
        source=(request.source or "ui").strip().lower(),
        page=(request.page or "").strip(),
        project_slug=request.project_slug,
        session_id=request.session_id,
        run_id=request.run_id,
        details_json=json.dumps(request.details) if request.details is not None else None,
        is_read=False,
    )
    db.add(rec)
    db.commit()
    db.refresh(rec)
    return {"notification": _serialize_notification(rec), **_counts(db)}


@router.post("/read-all")
def mark_all_read(db: Session = Depends(get_db_session)):
    unread_rows = db.exec(
        select(Notification).where(Notification.is_read == False)  # noqa: E712
    ).all()
    now = utc_now()
    for row in unread_rows:
        row.is_read = True
        row.read_at = now
        db.add(row)
    db.commit()
    return {"marked": len(unread_rows), **_counts(db)}


@router.patch("/{notification_id}")
def update_notification(
    notification_id: str,
    request: UpdateNotificationRequest,
    db: Session = Depends(get_db_session),
):
    rec = db.get(Notification, notification_id)
    if not rec:
        raise HTTPException(status_code=404, detail="Notification not found")
    rec.is_read = bool(request.is_read)
    rec.read_at = utc_now() if rec.is_read else None
    db.add(rec)
    db.commit()
    db.refresh(rec)
    return {"notification": _serialize_notification(rec), **_counts(db)}


@router.delete("/{notification_id}")
def delete_notification(
    notification_id: str,
    db: Session = Depends(get_db_session),
):
    rec = db.get(Notification, notification_id)
    if not rec:
        raise HTTPException(status_code=404, detail="Notification not found")
    db.delete(rec)
    db.commit()
    return {"deleted": True, **_counts(db)}


@router.delete("")
def clear_notifications(
    scope: str = Query(default="all"),
    db: Session = Depends(get_db_session),
):
    stmt = select(Notification)
    if scope == "read":
        stmt = stmt.where(Notification.is_read == True)  # noqa: E712
    rows = db.exec(stmt).all()
    for row in rows:
        db.delete(row)
    db.commit()
    return {"deleted_count": len(rows), **_counts(db)}
