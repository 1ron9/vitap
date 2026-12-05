from datetime import date, datetime, timezone
from uuid import UUID

from fastapi import HTTPException
from sqlalchemy import func, or_, select
from sqlalchemy.orm import Session

from app.modules.medication.models import OcrJobs, PrescriptionItems, Prescriptions
from app.modules.medication.prescription_schemas import (
    PrescriptionDetail,
    PrescriptionItem,
    PrescriptionMetadata,
    PrescriptionPage,
    PrescriptionPagination,
    PrescriptionSummary,
)
from app.shared.principal import AuthError, Principal


def require_prescription_user(principal: Principal) -> UUID:
    if principal.kind == "USER":
        return principal.id
    if principal.kind == "GUEST":
        raise AuthError(403, "LOGIN_REQUIRED", "Cần đăng nhập để quản lý đơn đã lưu")
    raise AuthError(401, "AUTH_REQUIRED", "Cần đăng nhập")


def owned_prescription(
    db: Session, principal: Principal, prescription_id: UUID, *, lock: bool = False
) -> Prescriptions:
    if principal.kind == "USER":
        owner = Prescriptions.user_id == principal.id
    elif principal.kind == "GUEST":
        owner = Prescriptions.guest_session_id == principal.id
    else:
        raise AuthError(401, "AUTH_REQUIRED", "Cần đăng nhập hoặc phiên Guest")

    statement = select(Prescriptions).where(
        Prescriptions.id == prescription_id, owner, Prescriptions.status != "DELETED"
    )
    if lock:
        statement = statement.with_for_update()
    prescription = db.scalar(statement.execution_options(populate_existing=True))
    if prescription is None:
        raise HTTPException(404, "Không tìm thấy đơn thuốc")

    expires_at = prescription.expires_at
    if expires_at is not None:
        if expires_at.tzinfo is None:
            expires_at = expires_at.replace(tzinfo=timezone.utc)
        if expires_at <= datetime.now(timezone.utc):
            raise HTTPException(404, "Không tìm thấy đơn thuốc")
    return prescription


def _items(db, prescription_id):
    return db.scalars(
        select(PrescriptionItems).where(PrescriptionItems.prescription_id == prescription_id)
        .order_by(PrescriptionItems.created_at, PrescriptionItems.id)
    ).all()


def _summary(row, count):
    return dict(
        id=row.id,
        status=row.status,
        prescription_date=row.prescription_date,
        prescriber_name=row.prescriber_name,
        healthcare_facility=row.healthcare_facility,
        created_at=row.created_at,
        updated_at=row.updated_at,
        item_count=count,
    )


def detail(db, prescription, items=None):
    if items is None:
        items = _items(db, prescription.id)
    latest_job = db.scalar(
        select(OcrJobs.id).where(OcrJobs.prescription_id == prescription.id)
        .order_by(OcrJobs.created_at.desc(), OcrJobs.id.desc()).limit(1)
    )
    return PrescriptionDetail(
        **_summary(prescription, len(items)),
        expires_at=prescription.expires_at,
        has_image=bool(prescription.original_file_url),
        source_type=prescription.source_type,
        latest_ocr_job_id=latest_job,
        items=[PrescriptionItem.model_validate(item) for item in items],
    )


def save(db: Session, principal: Principal, prescription_id: UUID, metadata: PrescriptionMetadata):
    require_prescription_user(principal)
    prescription = owned_prescription(db, principal, prescription_id, lock=True)
    fields = metadata.model_dump(exclude_unset=True)
    if prescription.status == "CONFIRMED":
        if any(getattr(prescription, name) != value for name, value in fields.items()):
            raise HTTPException(409, "Đơn đã được lưu với thông tin khác")
        return detail(db, prescription)
    if prescription.status != "PENDING_REVIEW":
        raise HTTPException(409, "Đơn chưa sẵn sàng để lưu")

    items = _items(db, prescription.id)
    if not items or any(item.verification_status not in {"VERIFIED_BY_USER", "EDITED_BY_USER"} for item in items):
        raise HTTPException(409, "Cần rà soát các khoản mục trước khi lưu đơn")
    for name, value in fields.items():
        setattr(prescription, name, value)
    prescription.status = "CONFIRMED"
    prescription.expires_at = None
    prescription.updated_at = datetime.now(timezone.utc)
    response = detail(db, prescription, items)
    db.commit()
    return response


def history(
    db: Session, principal: Principal, start: date | None, end: date | None, page: int, page_size: int
) -> PrescriptionPage:
    user_id = require_prescription_user(principal)
    if start is not None and end is not None and start > end:
        raise HTTPException(422, "Khoảng ngày kê đơn không hợp lệ")
    filters = [
        Prescriptions.user_id == user_id,
        Prescriptions.status == "CONFIRMED",
        or_(Prescriptions.expires_at.is_(None), Prescriptions.expires_at > datetime.now(timezone.utc)),
    ]
    if start is not None:
        filters.append(Prescriptions.prescription_date >= start)
    if end is not None:
        filters.append(Prescriptions.prescription_date <= end)

    total = db.scalar(select(func.count()).select_from(Prescriptions).where(*filters))
    count = select(func.count()).where(PrescriptionItems.prescription_id == Prescriptions.id).scalar_subquery()
    rows = db.execute(
        select(Prescriptions, count).where(*filters)
        .order_by(Prescriptions.created_at.desc(), Prescriptions.id.desc())
        .offset((page - 1) * page_size).limit(page_size)
    )
    return PrescriptionPage(
        items=[PrescriptionSummary(**_summary(row, item_count)) for row, item_count in rows],
        pagination=PrescriptionPagination(page=page, page_size=page_size, total=total),
    )
